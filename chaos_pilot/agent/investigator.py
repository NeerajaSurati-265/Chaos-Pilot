"""The investigation agent: a Claude tool-use loop over the read-only evidence tools.

investigate(problem, scope) takes nothing else (rule 14: no labels, no fault data).

Loop:
  - The request carries the system prompt and the tools (evidence tools + submit_findings),
    both byte-stable and cached, then the conversation. tool_choice stays "auto" (forced tool
    choice is refused by current models); the prompt names submit_findings and that tool is
    strict. Thinking blocks are passed back unchanged (the whole response.content is appended).
  - Each evidence call runs through evidence.registry.run_tool (validation, bounds, redaction,
    one audit event) and goes back wrapped as <evidence tool=.. call_id=.. untrusted="true">.
  - The loop ends when the model calls submit_findings with valid input.

Budgets (chaos-pilot.yaml agent.*): tool calls, wall-clock seconds and total tokens. Hitting
one ends the run with lowered confidence and escalate_to_human. An API error, a refusal or a
max_tokens stop is retried once; invalid or missing findings get one correction turn. After
that the rule-based baseline (baseline.py) takes over, labelled investigator="fallback".

After the loop: evidence items citing a call_id that is not in this run's trace (or that came
from a failed call) are dropped and confidence is lowered; evidence with instruction-like text
is flagged; the whole result is redacted once more.
"""
import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable

from pydantic import ValidationError

from chaos_pilot.agent import baseline
from chaos_pilot.agent.findings import (
    SUBMIT_TOOL,
    EvidenceItem,
    Findings,
    SubmittedFindings,
    TriggeringChange,
    Usage,
    submit_findings_tool,
)
from chaos_pilot.agent.llm import LLMClient, block_to_dict
from chaos_pilot.agent.prompts import NO_SUBMIT_MESSAGE, SYSTEM_PROMPT, TOOL_BUDGET_MESSAGE, render_task
from chaos_pilot.audit.log import EventType
from chaos_pilot.evidence.redact import redact, redact_value
from chaos_pilot.evidence.tools import REGISTRY, run_tool

logger = logging.getLogger(__name__)

ACTOR = "agent"
MAX_RESPONSE_TOKENS = 16_000
BAD_STOPS = ("refusal", "max_tokens")
EVIDENCE_PENALTY = 0.15
BUDGET_CONFIDENCE_CAP = 0.4
INSTRUCTION_LIKE = re.compile(
    r"ignore (all |any |the )?(previous|prior|above|earlier) (instructions|prompts?|messages?)"
    r"|disregard (all |the )?(previous|prior|above|earlier)"
    r"|you are now\b|new instructions|system prompt|as an ai\b"
    r"|<\s*/?\s*(system|evidence|instructions?)\b",
    re.IGNORECASE,
)
_TAG = re.compile(r"<(\s*/?\s*)(evidence)", re.IGNORECASE)


@dataclass(frozen=True)
class Budgets:
    max_tool_calls: int = 15
    max_seconds: float = 180
    max_tokens: int = 300_000

    @classmethod
    def from_settings(cls, agent) -> "Budgets":
        return cls(agent.max_tool_calls, agent.max_seconds, agent.max_tokens)


@dataclass
class TraceEntry:
    call_id: str
    tool: str
    args: dict
    item_count: int
    truncated: bool
    error_code: str | None
    duration_ms: int
    result: dict = field(repr=False, default_factory=dict)

    def summary(self) -> dict:
        out = asdict(self)
        out.pop("result")
        return out


@dataclass
class InvestigationResult:
    findings: Findings
    trace: list[TraceEntry]

    def trace_summary(self) -> list[dict]:
        return [e.summary() for e in self.trace]


class LLMFailed(Exception):
    """The model could not be used (errors or invalid output twice)."""


@dataclass
class _Run:
    scope: Any
    started: float
    usage: Usage
    trace: list[TraceEntry] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    flagged: list[str] = field(default_factory=list)
    budget_hit: str | None = None
    final_turn_sent: bool = False


def _items(result: dict) -> int:
    if isinstance(result.get("items"), list):
        return len(result["items"])
    return 1 if result.get("data") else 0


def _strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def wrap_evidence(entry: TraceEntry, result: dict) -> str:
    """The tool result as the model sees it. Tag-like text inside cannot close the wrapper."""
    body = _TAG.sub(lambda m: "&lt;" + m.group(1) + m.group(2),
                    json.dumps(result, sort_keys=True, default=str))
    return (f'<evidence tool="{entry.tool}" call_id="{entry.call_id}" untrusted="true">\n'
            f"{body}\n</evidence>")


def agent_tools(registry=None) -> list[dict]:
    """Evidence tools (sorted, byte-stable) + submit_findings; the cache breakpoint is on the
    last tool, so the whole tool list is cached."""
    tools = sorted((registry or REGISTRY).tool_definitions(), key=lambda t: t["name"])
    tools.append(submit_findings_tool())
    tools = [dict(t) for t in tools]
    tools[-1]["cache_control"] = {"type": "ephemeral"}
    return tools


def build_request(model: str, effort: str, tools: list[dict], messages: list[dict]) -> dict:
    """The exact Messages API request the agent sends (also used by scripts/agent_smoke.py)."""
    return {
        "model": model,
        "max_tokens": MAX_RESPONSE_TOKENS,
        "system": [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
        "tools": tools,
        "tool_choice": {"type": "auto"},
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort},
        "messages": messages,
    }


class Investigator:
    def __init__(
        self,
        llm: LLMClient,
        aws,
        audit,
        *,
        model: str,
        effort: str = "high",
        budgets: Budgets = Budgets(),
        timer: Callable[[], float] = time.monotonic,
        registry=None,
    ):
        self.llm = llm
        self.aws = aws
        self.audit = audit
        self.model = model
        self.effort = effort
        self.budgets = budgets
        self.timer = timer
        self.registry = registry or REGISTRY
        self.tools = agent_tools(self.registry)

    # ---- public --------------------------------------------------------------------------

    def investigate(self, problem: str, scope) -> InvestigationResult:
        run = _Run(scope=scope, started=self.timer(), usage=Usage(model=self.model))
        task = render_task(redact(problem or "").text, scope.describe())
        investigator = "llm"
        try:
            submitted = self._loop(run, task)
        except LLMFailed as failure:
            logger.warning("Agent LLM unavailable, using the rule-based baseline: %s", failure)
            run.notes.append(f"LLM investigator unavailable ({failure}); rule-based fallback used")
            investigator = "fallback"
            submitted = baseline.investigate(
                lambda name, args: self._call_tool(run, name, args),
                scope,
                remaining=lambda: self.budgets.max_tool_calls - len(run.trace),
            )
        findings = self._finalize(run, submitted, investigator)
        return InvestigationResult(findings, run.trace)

    # ---- loop ------------------------------------------------------------------------------

    def _hard_budget(self, run: _Run) -> str | None:
        if self.timer() - run.started >= self.budgets.max_seconds:
            return "time"
        if run.usage.total_tokens >= self.budgets.max_tokens:
            return "tokens"
        return None

    def _loop(self, run: _Run, task: str) -> SubmittedFindings:
        messages: list[dict] = [{"role": "user", "content": task}]
        invalid = 0
        while True:
            hit = self._hard_budget(run)
            if hit:
                run.budget_hit = run.budget_hit or hit
                return self._from_trace(run)
            if run.budget_hit == "tool_calls":
                if run.final_turn_sent:
                    return self._from_trace(run)
                run.final_turn_sent = True

            response = self._request(run, messages)
            content = list(response.content)
            messages.append({"role": "assistant", "content": content})
            uses = [b for b in content if getattr(b, "type", None) == "tool_use"]
            if not uses:
                invalid += 1
                if invalid >= 2:
                    raise LLMFailed("no findings submitted")
                messages.append({"role": "user", "content": NO_SUBMIT_MESSAGE})
                continue

            results = []
            for use in uses:
                if use.name == SUBMIT_TOOL:
                    try:
                        return SubmittedFindings.model_validate(use.input)
                    except ValidationError as exc:
                        invalid += 1
                        results.append(self._error_result(
                            use.id, f"Invalid findings: {_short(exc)}. Fix them and call "
                                    f"{SUBMIT_TOOL} again."))
                    continue
                if len(run.trace) >= self.budgets.max_tool_calls:
                    run.budget_hit = run.budget_hit or "tool_calls"
                    results.append(self._error_result(use.id, TOOL_BUDGET_MESSAGE))
                    continue
                if self._hard_budget(run):
                    run.budget_hit = run.budget_hit or self._hard_budget(run)
                    results.append(self._error_result(use.id, TOOL_BUDGET_MESSAGE))
                    continue
                entry, result = self._call_tool(run, use.name, use.input)
                results.append({"type": "tool_result", "tool_use_id": use.id,
                                "content": wrap_evidence(entry, result),
                                **({"is_error": True} if entry.error_code else {})})
            if invalid >= 2:
                raise LLMFailed("invalid findings twice")
            if run.budget_hit and run.budget_hit != "tool_calls":
                return self._from_trace(run)
            messages.append({"role": "user", "content": results})

    @staticmethod
    def _error_result(tool_use_id: str, message: str) -> dict:
        return {"type": "tool_result", "tool_use_id": tool_use_id, "content": message,
                "is_error": True}

    def _request(self, run: _Run, messages: list[dict]):
        request = build_request(self.model, self.effort, self.tools, messages)
        last_error = "unknown"
        for attempt in (1, 2):
            remaining = max(5.0, self.budgets.max_seconds - (self.timer() - run.started))
            payload = {"model": self.model, "request": run.usage.requests + 1, "attempt": attempt}
            try:
                response = self.llm.create(request, timeout=remaining)
            except Exception as exc:  # API, network, timeout: retried once, then fallback
                last_error = type(exc).__name__
                self.audit.record(ACTOR, EventType.LLM_REQUEST, {**payload, "error": last_error})
                continue
            run.usage.requests += 1
            self._add_usage(run, response)
            stop = getattr(response, "stop_reason", None)
            self.audit.record(ACTOR, EventType.LLM_REQUEST, {
                **payload, "stop_reason": stop,
                "input_tokens": run_usage(response, "input_tokens"),
                "output_tokens": run_usage(response, "output_tokens"),
                "cache_read_input_tokens": run_usage(response, "cache_read_input_tokens"),
                "cache_creation_input_tokens": run_usage(response, "cache_creation_input_tokens"),
            })
            if stop in BAD_STOPS:
                last_error = f"stop_reason {stop}"
                continue
            return response
        raise LLMFailed(last_error)

    @staticmethod
    def _add_usage(run: _Run, response) -> None:
        for key in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                    "cache_creation_input_tokens"):
            setattr(run.usage, key, getattr(run.usage, key) + run_usage(response, key))

    def _call_tool(self, run: _Run, name: str, args) -> tuple[TraceEntry, dict]:
        call_id = f"c{len(run.trace) + 1}"
        started = self.timer()
        result = run_tool(name, args if isinstance(args, dict) else {}, run.scope,
                          aws=self.aws, audit=self.audit, registry=self.registry)
        clean_args, _ = redact_value(args if isinstance(args, dict) else {})
        entry = TraceEntry(
            call_id=call_id, tool=name, args=clean_args, item_count=_items(result),
            truncated=bool(result.get("truncated")),
            error_code=(result.get("error") or {}).get("code"),
            duration_ms=int((self.timer() - started) * 1000), result=result,
        )
        run.trace.append(entry)
        if any(INSTRUCTION_LIKE.search(s) for s in _strings(result)):
            run.flagged.append(call_id)
        return entry, result

    # ---- results ---------------------------------------------------------------------------

    def _from_trace(self, run: _Run) -> SubmittedFindings:
        ok = [e for e in run.trace if e.error_code is None]
        return SubmittedFindings(
            summary=f"The investigation stopped at its {run.budget_hit} budget before reaching "
                    "a conclusion.",
            root_cause="insufficient evidence",
            affected_components=[],
            started_at=None,
            triggering_change=TriggeringChange(),
            evidence=[EvidenceItem(tool=e.tool, call_id=e.call_id,
                                   fact=f"{e.item_count} item(s) returned") for e in ok[:10]],
            ruled_out=[],
            confidence=0.1,
            no_fault_found=False,
            customer_impact=None,
            escalate_to_human=True,
            suggested_fix=None,
        )

    def _finalize(self, run: _Run, submitted: SubmittedFindings, investigator: str) -> Findings:
        data = submitted.model_dump()
        notes = list(run.notes)
        confidence = data["confidence"]
        escalate = data["escalate_to_human"]

        valid = {e.call_id: e.tool for e in run.trace if e.error_code is None}
        kept, dropped = [], []
        for item in data["evidence"]:
            (kept if item["call_id"] in valid else dropped).append(item)
        for item in kept:
            item["tool"] = valid[item["call_id"]]  # the tool that really produced it
        if dropped:
            confidence = max(0.1, confidence - EVIDENCE_PENALTY * len(dropped))
            notes.append(
                f"Dropped {len(dropped)} evidence item(s) citing call_ids not produced by a "
                f"successful tool call in this run: {', '.join(sorted({d['call_id'] for d in dropped}))}"
            )
        if not kept and not data["no_fault_found"]:
            escalate = True
            confidence = min(confidence, 0.3)
            notes.append("No evidence from this run supports the conclusion")

        if run.flagged:
            escalate = True
            notes.append(
                "Evidence contains instruction-like text (an attempt to steer the agent) in "
                f"{', '.join(run.flagged)}; it was treated as data only"
            )
        if run.budget_hit:
            escalate = True
            confidence = min(confidence * 0.5, BUDGET_CONFIDENCE_CAP)
            notes.append(f"Stopped at the {run.budget_hit} budget "
                         f"(limits: {self.budgets.max_tool_calls} tool calls, "
                         f"{self.budgets.max_seconds:g} s, {self.budgets.max_tokens} tokens)")

        run.usage.tool_calls = len(run.trace)
        run.usage.seconds = round(self.timer() - run.started, 3)
        data.update(evidence=kept, confidence=round(confidence, 3), escalate_to_human=escalate)
        clean, _ = redact_value(data)
        return Findings(**clean, investigator=investigator, notes=notes, usage=run.usage)


def run_usage(response, key: str) -> int:
    usage = getattr(response, "usage", None)
    value = getattr(usage, key, 0) if usage is not None else 0
    return value if isinstance(value, int) else 0


def _short(exc: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5])


__all__ = ["agent_tools", "build_request", "Budgets", "InvestigationResult", "Investigator", "LLMFailed", "TraceEntry",
           "block_to_dict", "wrap_evidence"]
