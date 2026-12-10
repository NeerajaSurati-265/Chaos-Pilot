"""Findings: what the agent concluded, in the spec §10 shape.

There is deliberately no field that labels the kind of failure. Evidence items cite the
call_id of a tool call made in this run; investigator.py drops any that don't.
"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ROLLBACK = "rollback_to_previous_revision"
RESTORE_SG_RULE = "restore_security_group_rule"
FORCE_NEW_DEPLOYMENT = "force_new_deployment"
SCALE_UP = "scale_service_up"
ESCALATE = "escalate_to_human"
FIX_ACTIONS = (ROLLBACK, RESTORE_SG_RULE, FORCE_NEW_DEPLOYMENT, SCALE_UP)
CHANGE_TYPES = ("deployment", "config", "infra", "none", "unknown")

SUBMIT_TOOL = "submit_findings"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvidenceItem(_Strict):
    tool: str
    call_id: str
    fact: str


class RuledOut(_Strict):
    hypothesis: str
    why: str


class TriggeringChange(_Strict):
    type: Literal["deployment", "config", "infra", "none", "unknown"] = "unknown"
    ref: str | None = None


class SuggestedFix(_Strict):
    """A hint for the fix planner. It never authorizes anything and carries no parameters:
    the planner derives every parameter from fresh evidence."""
    action: Literal[
        "rollback_to_previous_revision", "restore_security_group_rule",
        "force_new_deployment", "scale_service_up", "escalate_to_human",
    ]
    service: str
    reason: str


class Usage(_Strict):
    model: str = ""
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    tool_calls: int = 0
    seconds: float = 0.0

    @property
    def total_tokens(self) -> int:
        return (self.input_tokens + self.output_tokens + self.cache_creation_input_tokens
                + self.cache_read_input_tokens)


class SubmittedFindings(_Strict):
    """Exactly what the model submits through the submit_findings tool."""
    summary: str
    root_cause: str
    affected_components: list[str]
    started_at: str | None
    triggering_change: TriggeringChange
    evidence: list[EvidenceItem]
    ruled_out: list[RuledOut]
    confidence: float = Field(ge=0.0, le=1.0)
    no_fault_found: bool
    customer_impact: str | None
    escalate_to_human: bool
    suggested_fix: SuggestedFix | None


class Findings(SubmittedFindings):
    """SubmittedFindings plus what the harness adds."""
    investigator: Literal["llm", "fallback"] = "llm"
    notes: list[str] = []
    usage: Usage = Usage()


def submit_findings_tool() -> dict:
    """The tool the model calls to finish. strict: every field required, optional ones null.
    No numeric bounds in the schema (validated by Pydantic afterwards)."""
    nullable_str = {"type": ["string", "null"]}
    string = {"type": "string"}

    def obj(properties: dict) -> dict:
        return {"type": "object", "properties": properties,
                "required": sorted(properties), "additionalProperties": False}

    schema = obj({
        "summary": {**string, "description": "One plain-English sentence."},
        "root_cause": {**string, "description": "What is wrong and why, or 'insufficient evidence'."},
        "affected_components": {"type": "array", "items": string,
                                "description": "Services or resources that are affected."},
        "started_at": {**nullable_str, "description": "ISO 8601 time the problem started, or null."},
        "triggering_change": obj({
            "type": {"type": "string", "enum": list(CHANGE_TYPES)},
            "ref": {**nullable_str, "description": "e.g. a task definition revision, or null."},
        }),
        "evidence": {"type": "array", "items": obj({
            "tool": string,
            "call_id": {**string, "description": "The call_id of the tool result this fact comes from."},
            "fact": string,
        })},
        "ruled_out": {"type": "array", "items": obj({"hypothesis": string, "why": string})},
        "confidence": {"type": "number", "description": "0 to 1: probability the root cause is right."},
        "no_fault_found": {"type": "boolean"},
        "customer_impact": {**nullable_str, "description": "What customers experience, or null."},
        "escalate_to_human": {"type": "boolean"},
        "suggested_fix": {
            "anyOf": [
                obj({
                    "action": {"type": "string", "enum": [*FIX_ACTIONS, ESCALATE]},
                    "service": string,
                    "reason": string,
                }),
                {"type": "null"},
            ],
        },
    })
    return {
        "name": SUBMIT_TOOL,
        "description": (
            "Submit the final findings of this investigation. Call it exactly once, when you "
            "are done. Cite only call_ids of tool results you received in this conversation."
        ),
        "input_schema": schema,
        "strict": True,
    }
