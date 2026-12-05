from dataclasses import asdict, dataclass
from typing import Protocol

from chaos_pilot.incidents.models import Incident, IncidentState


@dataclass(frozen=True)
class Notification:
    """What a human (or a later SNS/email notifier) is told when an incident ends."""
    incident_id: str
    scenario: str
    state: str
    likely_cause: str | None
    policy_decision: str | None
    executed_action: str | None
    verification_result: str  # "passed", "failed" or "not run"
    recovery_seconds: float | None
    human_intervention: bool
    needs_human_attention: bool = False
    escalation_reason: str | None = None
    evidence: dict | None = None
    cleanup_verified: bool | None = None  # None: no cleanup was attempted
    failure_reason: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


class Notifier(Protocol):
    """Sends one notification per finished incident.

    Implementations may raise; the pipeline records the error on the timeline and never lets it
    change the incident. A future SNS notifier only has to implement this method.
    """

    def notify(self, notification: Notification) -> None: ...


def build_notification(incident: Incident) -> Notification:
    verification = incident.verification
    if verification is None:
        verification_result = "not run"
    else:
        verification_result = "passed" if verification.passed else "failed"

    escalated = incident.state is IncidentState.ESCALATED
    decision = incident.policy_decision
    diagnosis = incident.diagnosis
    cleanup = incident.cleanup
    return Notification(
        incident_id=incident.id,
        scenario=incident.scenario,
        state=incident.state.value,
        likely_cause=diagnosis.likely_cause if diagnosis else None,
        policy_decision=decision.decision.value if decision else None,
        executed_action=incident.remediation,
        verification_result=verification_result,
        recovery_seconds=incident.recovery_seconds,
        human_intervention=incident.human_intervention,
        needs_human_attention=escalated,
        escalation_reason=("; ".join(decision.reasons) if escalated and decision else None),
        evidence=_evidence(incident) if escalated else None,
        cleanup_verified=cleanup.verified if cleanup and cleanup.attempted else None,
        failure_reason=incident.failure_reason,
    )


def _evidence(incident: Incident) -> dict:
    diagnosis = incident.diagnosis
    return {
        "signals": [
            {"source": s.source, "name": s.name, "value": s.value} for s in incident.signals
        ],
        "diagnosis": {
            "likely_cause": diagnosis.likely_cause,
            "confidence": diagnosis.confidence,
            "explanation": diagnosis.explanation,
            "recommended_action": diagnosis.recommended_action,
        } if diagnosis else None,
    }
