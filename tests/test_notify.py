import json
import logging

import pytest

from chaos_pilot.core.pipeline import Pipeline
from chaos_pilot.incidents.models import Decision, IncidentState, PolicyDecision
from chaos_pilot.incidents.store import IncidentStore
from chaos_pilot.investigator.rule_based import RuleBasedInvestigator
from chaos_pilot.notify import LogNotifier
from chaos_pilot.policy.engine import DEFAULT_RULES, PolicyEngine
from chaos_pilot.remediation.engine import RemediationEngine
from tests.test_pipeline import UNCLEAR_SIGNALS, FakeScenario, run
from tests.test_remediation_engine import FakeExecutor

S = IncidentState


class Recorder:
    def __init__(self):
        self.sent = []

    def notify(self, notification):
        self.sent.append(notification)


class Broken:
    def notify(self, notification):
        raise ConnectionError("sns down")


class DenyPolicy(PolicyEngine):
    def decide(self, diagnosis, experiments_enabled, *, scenario):
        return PolicyDecision(diagnosis.recommended_action, Decision.DENY, ("denied for test",))


def make(notifier, policy=None):
    return Pipeline(
        store=IncidentStore(),
        investigator=RuleBasedInvestigator(),
        policy=policy or PolicyEngine(),
        remediation=RemediationEngine([FakeExecutor()], allowed_actions=DEFAULT_RULES),
        experiments_enabled=lambda: True,
        approval_timeout=5,
        notifier=notifier,
    )


def notes(incident):
    return [e.note for e in incident.timeline]


def test_resolved_payload():
    rec = Recorder()
    incident = run(make(rec), FakeScenario())
    (n,) = rec.sent
    assert incident.state is S.RESOLVED
    assert (n.incident_id, n.scenario, n.state) == (incident.id, "bad_deployment", "RESOLVED")
    assert n.likely_cause == incident.diagnosis.likely_cause
    assert n.policy_decision == "AUTO"
    assert n.executed_action == "ran rollback_to_previous_revision"
    assert n.verification_result == "passed"
    assert n.recovery_seconds == incident.recovery_seconds is not None
    assert n.human_intervention is False and n.needs_human_attention is False
    assert n.evidence is None and n.cleanup_verified is True
    assert "Notification sent: RESOLVED" in notes(incident)


def test_failed_is_notified_with_failed_verification():
    rec = Recorder()
    incident = run(make(rec), FakeScenario(verified=False))
    (n,) = rec.sent
    assert (incident.state, n.state, n.verification_result) == (S.FAILED, "FAILED", "failed")
    assert n.recovery_seconds is None and "healthy" in n.failure_reason


def test_failure_before_verification_says_not_run():
    rec = Recorder()
    run(make(rec), FakeScenario(detected=False))
    (n,) = rec.sent
    assert n.state == "FAILED" and n.verification_result == "not run"
    assert n.policy_decision is None and n.executed_action is None


def test_rejected_is_notified():
    rec = Recorder()
    incident = run(make(rec, DenyPolicy()), FakeScenario())
    (n,) = rec.sent
    assert (incident.state, n.state, n.policy_decision) == (S.REJECTED, "REJECTED", "DENY")
    assert n.executed_action is None and n.needs_human_attention is False


def test_escalated_needs_human_attention_with_evidence_and_reason():
    rec = Recorder()
    incident = run(make(rec), FakeScenario(signals=UNCLEAR_SIGNALS))
    (n,) = rec.sent
    assert (incident.state, n.state) == (S.ESCALATED, "ESCALATED")
    assert n.needs_human_attention is True and n.human_intervention is True
    assert "AI recommended human review" in n.escalation_reason
    assert n.evidence["signals"] == [
        {"source": "ecs", "name": "revision_changed", "value": False}
    ]
    assert n.evidence["diagnosis"]["recommended_action"] == "escalate_to_human"
    assert n.executed_action is None


def test_aborted_is_notified():
    rec = Recorder()
    pipeline = make(rec)
    scenario = FakeScenario()
    incident = pipeline.start(scenario)
    pipeline.kill_switch.engage("test stop")
    pipeline.run(incident, scenario)
    (n,) = rec.sent
    assert (incident.state, n.state) == (S.ABORTED, "ABORTED")


def test_unexpected_error_still_notified_once():
    rec = Recorder()
    incident = run(make(rec), FakeScenario(raise_on="detect"))
    assert incident.state is S.FAILED
    assert len(rec.sent) == 1


@pytest.mark.parametrize("scenario_kwargs", [{}, {"verified": False}, {"signals": UNCLEAR_SIGNALS}])
def test_exactly_one_notification_per_incident(scenario_kwargs):
    rec = Recorder()
    incident = run(make(rec), FakeScenario(**scenario_kwargs))
    assert len(rec.sent) == 1
    assert sum(n.startswith("Notification sent") for n in notes(incident)) == 1


def test_notifier_failure_never_changes_the_incident():
    incident = run(make(Broken()), FakeScenario())
    assert incident.state is S.RESOLVED
    assert incident.failure_reason is None
    assert any("Notification failed: ConnectionError: sns down" in n for n in notes(incident))
    assert not any(n.startswith("Notification sent") for n in notes(incident))


def test_notifier_failure_on_a_failed_incident_keeps_failed():
    incident = run(make(Broken()), FakeScenario(verified=False))
    assert incident.state is S.FAILED
    assert any("Notification failed" in n for n in notes(incident))


def test_default_notifier_is_the_log_notifier_and_logs_one_line(caplog):
    pipeline = make(None)
    assert isinstance(pipeline.notifier, LogNotifier)
    with caplog.at_level(logging.INFO, logger="chaos_pilot.notify.log"):
        incident = run(pipeline, FakeScenario())
    records = [r for r in caplog.records if r.name == "chaos_pilot.notify.log"]
    assert len(records) == 1 and records[0].levelno == logging.INFO
    payload = json.loads(records[0].getMessage().split(" ", 1)[1])
    assert payload["incident_id"] == incident.id and payload["state"] == "RESOLVED"
    assert "Notification sent: RESOLVED" in notes(incident)


def test_escalation_is_logged_as_a_warning(caplog):
    with caplog.at_level(logging.INFO, logger="chaos_pilot.notify.log"):
        run(make(None), FakeScenario(signals=UNCLEAR_SIGNALS))
    records = [r for r in caplog.records if r.name == "chaos_pilot.notify.log"]
    assert len(records) == 1 and records[0].levelno == logging.WARNING


def test_notification_does_not_move_recovery_seconds():
    incident = run(make(Recorder()), FakeScenario())
    before = incident.recovery_seconds
    incident.add_note("later entry")
    assert incident.recovery_seconds == before
