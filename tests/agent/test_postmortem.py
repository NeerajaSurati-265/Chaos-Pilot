from chaos_pilot.agent.postmortem import render, render_template

INCIDENT = {
    "incident_id": "inc-1", "state": "RESOLVED", "env": "staging", "problem": "payments fail",
    "opened_at": "2026-12-11T10:00:00+00:00",
    "findings": {
        "summary": "payments-api crashes", "root_cause": "bad config", "confidence": 0.8,
        "investigator": "llm", "customer_impact": "payments failed for 20 minutes",
        "triggering_change": {"type": "deployment", "ref": "payments-api:8"},
        "evidence": [{"tool": "get_logs", "call_id": "c2", "fact": "KeyError PAYMENTS_URL"}],
        "ruled_out": [{"hypothesis": "network", "why": "targets healthy elsewhere"}],
        "notes": ["note one"],
        "usage": {"model": "m", "requests": 3, "input_tokens": 1000, "output_tokens": 200,
                  "cache_read_input_tokens": 500, "cache_creation_input_tokens": 0,
                  "tool_calls": 4, "seconds": 12.5},
    },
    "fix_proposal": {"action": "rollback_to_previous_revision", "service": "payments-api",
                     "env": "staging", "rationale": "rev 7 was healthy", "undo_plan": "roll forward"},
    "policy": {"decision": "HUMAN_APPROVAL", "reasons": ["staging needs approval"]},
    "remediation_result": {"status": "SUCCEEDED", "detail": "Rolled back"},
    "verification": [{"name": "running == desired", "passed": True, "detail": "2/2"}],
    "timeline": [{"at": "t0", "state": "INVESTIGATING", "note": "started"}],
}


def test_template_has_every_section():
    text = render_template(INCIDENT)
    for part in ("# Postmortem: inc-1", "payments failed for 20 minutes", "bad config",
                 "Triggering change: deployment payments-api:8", "[c2] get_logs: KeyError",
                 "network: targets healthy", "rollback_to_previous_revision on payments-api",
                 "Undo:** roll forward", "HUMAN_APPROVAL", "PASS running == desired",
                 "note one", "3 request(s), 1700 tokens", "4 tool call(s)"):
        assert part in text, part


def test_template_with_nothing_filled_in():
    text = render_template({"incident_id": "inc-2"})
    assert "No fix proposed" in text and "- not run" in text


def test_polish_failure_falls_back_to_template():
    def broken(_):
        raise RuntimeError("api down")
    assert render(INCIDENT, polish=broken) == render_template(INCIDENT)
    assert render(INCIDENT, polish=lambda t: "polished") == "polished"
    assert render(INCIDENT, polish=lambda t: "  ") == render_template(INCIDENT)
