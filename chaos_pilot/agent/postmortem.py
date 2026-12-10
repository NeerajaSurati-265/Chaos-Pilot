"""Postmortem text from an incident record (a plain dict, e.g. Incident.to_dict()).

The template always works. An optional `polish` callable (e.g. an LLM rewrite) may improve the
wording; any error in it falls back to the template, which is what gets stored.
"""
import logging
from typing import Callable

logger = logging.getLogger(__name__)


def _line(value, empty="n/a") -> str:
    return str(value) if value not in (None, "", [], {}) else empty


def _usage_line(usage: dict | None) -> str:
    if not usage:
        return "n/a"
    total = sum(usage.get(k, 0) for k in ("input_tokens", "output_tokens",
                                           "cache_read_input_tokens",
                                           "cache_creation_input_tokens"))
    return (f"{usage.get('model') or 'model n/a'}: {usage.get('requests', 0)} request(s), "
            f"{total} tokens (input {usage.get('input_tokens', 0)}, output "
            f"{usage.get('output_tokens', 0)}, cache read {usage.get('cache_read_input_tokens', 0)}, "
            f"cache write {usage.get('cache_creation_input_tokens', 0)}), "
            f"{usage.get('tool_calls', 0)} tool call(s), {usage.get('seconds', 0)} s")


def render_template(incident: dict) -> str:
    f = incident.get("findings") or {}
    fix = incident.get("fix_proposal") or {}
    policy = incident.get("policy") or {}
    out = [
        f"# Postmortem: {incident.get('incident_id', '?')}",
        "",
        f"- **Status:** {_line(incident.get('state'))}",
        f"- **Environment:** {_line(incident.get('env'))}",
        f"- **Reported problem:** {_line(incident.get('problem'))}",
        f"- **Opened:** {_line(incident.get('opened_at'))}",
        "",
        "## Summary",
        _line(f.get("summary")),
        "",
        "## Customer impact",
        _line(f.get("customer_impact"), "Not measured."),
        "",
        "## Root cause",
        f"{_line(f.get('root_cause'))} (confidence {_line(f.get('confidence'))}, "
        f"investigator {_line(f.get('investigator'))})",
    ]
    change = f.get("triggering_change") or {}
    if change.get("type") not in (None, "unknown", "none"):
        out.append(f"Triggering change: {change.get('type')} {_line(change.get('ref'), '')}".rstrip())
    out += ["", "## Evidence"]
    out += [f"- [{e.get('call_id')}] {e.get('tool')}: {e.get('fact')}"
            for e in f.get("evidence", [])] or ["- none"]
    out += ["", "## Ruled out"]
    out += [f"- {r.get('hypothesis')}: {r.get('why')}" for r in f.get("ruled_out", [])] or ["- none"]
    out += ["", "## Fix"]
    if fix.get("action") and fix.get("action") != "escalate_to_human":
        out += [f"- **Action:** {fix['action']} on {fix.get('service')} in {fix.get('env')}",
                f"- **Why:** {_line(fix.get('rationale'))}",
                f"- **Undo:** {_line(fix.get('undo_plan'))}"]
    else:
        out.append(f"No fix proposed: {_line(fix.get('reason'), 'escalated to a human')}")
    out.append(f"- **Policy:** {_line(policy.get('decision'))} "
               f"({'; '.join(policy.get('reasons', [])) or 'n/a'})")
    remediation = incident.get("remediation_result") or {}
    if remediation:
        out.append(f"- **Executed:** {remediation.get('status')} {_line(remediation.get('detail'), '')}"
                   .rstrip())
    out += ["", "## Verification"]
    out += [f"- {'PASS' if c.get('passed') else 'FAIL'} {c.get('name')}: {c.get('detail', '')}"
            for c in incident.get("verification", [])] or ["- not run"]
    out += ["", "## Timeline"]
    out += [f"- {e.get('at')} {e.get('state')}: {e.get('note', '')}"
            for e in incident.get("timeline", [])] or ["- none"]
    if f.get("notes"):
        out += ["", "## Notes"] + [f"- {n}" for n in f["notes"]]
    out += ["", "## Cost", _usage_line(f.get("usage")), "",
            "## Follow-ups",
            "- Confirm the root cause with the service owner.",
            "- Decide whether a regression test should cover this."]
    return "\n".join(out) + "\n"


def render(incident: dict, polish: Callable[[str], str] | None = None) -> str:
    text = render_template(incident)
    if polish is None:
        return text
    try:
        polished = polish(text)
        if isinstance(polished, str) and polished.strip():
            return polished
    except Exception as exc:  # the template is always good enough
        logger.warning("Postmortem polish failed, using the template: %s", exc)
    return text
