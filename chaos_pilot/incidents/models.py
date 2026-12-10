from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from uuid import uuid4


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class IncidentState(str, Enum):
    PENDING = "PENDING"  # created, nothing injected yet
    INJECTED = "INJECTED"
    DETECTED = "DETECTED"
    INVESTIGATING = "INVESTIGATING"
    POLICY_DECIDED = "POLICY_DECIDED"
    REHEARSING = "REHEARSING"  # v2 only (rehearsal itself arrives in M8)
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    REMEDIATING = "REMEDIATING"
    VERIFYING = "VERIFYING"
    RESOLVED = "RESOLVED"
    REJECTED = "REJECTED"
    ESCALATED = "ESCALATED"
    ABORTED = "ABORTED"
    FAILED = "FAILED"


TERMINAL_STATES = {
    IncidentState.RESOLVED,
    IncidentState.REJECTED,
    IncidentState.ESCALATED,
    IncidentState.ABORTED,
    IncidentState.FAILED,
}

ALLOWED_TRANSITIONS = {
    IncidentState.PENDING: {IncidentState.INJECTED},
    IncidentState.INJECTED: {IncidentState.DETECTED},
    IncidentState.DETECTED: {IncidentState.INVESTIGATING},
    IncidentState.INVESTIGATING: {IncidentState.POLICY_DECIDED},
    IncidentState.POLICY_DECIDED: {
        IncidentState.REMEDIATING,
        IncidentState.AWAITING_APPROVAL,
        IncidentState.REJECTED,
        IncidentState.ESCALATED,
    },
    IncidentState.AWAITING_APPROVAL: {IncidentState.REMEDIATING, IncidentState.REJECTED},
    IncidentState.REMEDIATING: {IncidentState.VERIFYING},
    IncidentState.VERIFYING: {IncidentState.RESOLVED},
}


class InvalidTransition(Exception):
    pass


@dataclass(frozen=True)
class Signal:
    """A deterministic observation, e.g. an ECS service event or ALB health."""
    source: str
    name: str
    value: Any
    observed_at: datetime = field(default_factory=utc_now)


@dataclass(frozen=True)
class Diagnosis:
    """What the AI investigator thinks happened. It never authorizes anything."""
    likely_cause: str
    confidence: float
    explanation: str
    recommended_action: str
    # Which investigator produced this: "rule_based", "llm" or "rule_based_fallback".
    investigator: str = "rule_based"


class Decision(str, Enum):
    AUTO = "AUTO"
    HUMAN_APPROVAL = "HUMAN_APPROVAL"
    DENY = "DENY"
    # A human should look at this. Nothing is executed.
    ESCALATE = "ESCALATE"


@dataclass(frozen=True)
class PolicyDecision:
    action: str
    decision: Decision
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    detail: str = ""


@dataclass(frozen=True)
class VerificationResult:
    checks: tuple[CheckResult, ...]

    @property
    def passed(self) -> bool:
        return bool(self.checks) and all(check.passed for check in self.checks)


@dataclass(frozen=True)
class TimelineEvent:
    state: IncidentState
    at: datetime
    note: str = ""


@dataclass(frozen=True)
class CleanupResult:
    """What happened to the injected fault afterwards, and whether the revert was checked."""
    attempted: bool
    skipped_reason: str | None = None
    succeeded: bool | None = None
    error: str | None = None
    verified: bool | None = None
    verification_detail: str | None = None

    def summary(self) -> str:
        if not self.attempted:
            return f"Cleanup skipped: {self.skipped_reason}"
        head = "Cleanup completed" if self.succeeded else f"Cleanup failed: {self.error}"
        sep = "," if self.succeeded else ";"
        check = "verified" if self.verified else "NOT verified"
        return f"{head}{sep} revert {check}: {self.verification_detail}"

    def to_dict(self) -> dict:
        return {
            "attempted": self.attempted,
            "skipped_reason": self.skipped_reason,
            "succeeded": self.succeeded,
            "error": self.error,
            "verified": self.verified,
            "verification_detail": self.verification_detail,
        }


@dataclass
class Incident:
    scenario: str
    id: str = field(default_factory=lambda: f"inc-{uuid4().hex[:8]}")
    state: IncidentState = IncidentState.PENDING
    signals: list[Signal] = field(default_factory=list)
    diagnosis: Diagnosis | None = None
    policy_decision: PolicyDecision | None = None
    remediation: str | None = None
    remediation_result: Any = None  # RemediationResult; Any avoids a circular import
    verification: VerificationResult | None = None
    human_intervention: bool = False
    failure_reason: str | None = None
    abort_reason: str | None = None
    # Known-good state captured before the fault, the fault itself, and the cleanup outcome.
    pre_injection_state: dict | None = None
    injected_fault: dict | None = None
    cleanup: CleanupResult | None = None
    # Set when a human acknowledges an unverified cleanup (clears the start gate).
    cleanup_acknowledgement: dict | None = None
    timeline: list[TimelineEvent] = field(default_factory=list)

    def __post_init__(self):
        if not self.timeline:
            self.timeline.append(TimelineEvent(self.state, utc_now(), "Incident opened"))

    def add_note(self, note: str):
        self.timeline.append(TimelineEvent(self.state, utc_now(), note))

    def acknowledge_cleanup(self, reason: str):
        self.cleanup_acknowledgement = {"reason": reason, "at": utc_now().isoformat()}
        self.add_note(f"Unverified cleanup acknowledged by a human: {reason}")

    def transition(self, new_state: IncidentState, note: str = ""):
        if self.state in TERMINAL_STATES:
            raise InvalidTransition(f"{self.id} is already {self.state.value}")

        allowed = ALLOWED_TRANSITIONS.get(self.state, set())
        if new_state not in allowed:
            raise InvalidTransition(
                f"{self.id}: cannot go from {self.state.value} to {new_state.value}"
            )

        self.state = new_state
        self.timeline.append(TimelineEvent(new_state, utc_now(), note))

    def fail(self, reason: str):
        # Any non-terminal step can fail. Failure is recorded, never hidden.
        if self.state in TERMINAL_STATES:
            raise InvalidTransition(f"{self.id} is already {self.state.value}")

        self.failure_reason = reason
        self.state = IncidentState.FAILED
        self.timeline.append(TimelineEvent(IncidentState.FAILED, utc_now(), reason))

    def abort(self, reason: str):
        # An operator stop (kill switch), not a malfunction: kept apart from FAILED.
        if self.state in TERMINAL_STATES:
            raise InvalidTransition(f"{self.id} is already {self.state.value}")

        self.abort_reason = reason
        self.state = IncidentState.ABORTED
        self.timeline.append(TimelineEvent(IncidentState.ABORTED, utc_now(), reason))

    def _first_at(self, state: IncidentState) -> datetime | None:
        return next((e.at for e in self.timeline if e.state is state), None)

    @property
    def detect_seconds(self) -> float | None:
        # Measured from the INJECTED entry (injection succeeded) to the DETECTED entry.
        injected, detected = self._first_at(IncidentState.INJECTED), self._first_at(
            IncidentState.DETECTED
        )
        if injected is None or detected is None:
            return None
        return (detected - injected).total_seconds()

    @property
    def recovery_seconds(self) -> float | None:
        # Measured from detection to the RESOLVED entry. Entries added after the terminal
        # state (cleanup) must not move the end point.
        if self.state is not IncidentState.RESOLVED:
            return None
        detected = self._first_at(IncidentState.DETECTED) or self.timeline[0].at
        return (self._first_at(IncidentState.RESOLVED) - detected).total_seconds()

    def report(self) -> dict:
        return {
            "incident_id": self.id,
            "scenario": self.scenario,
            "state": self.state.value,
            "detected_signals": [
                {"source": s.source, "name": s.name, "value": s.value}
                for s in self.signals
            ],
            "likely_cause": self.diagnosis.likely_cause if self.diagnosis else None,
            "confidence": self.diagnosis.confidence if self.diagnosis else None,
            "explanation": self.diagnosis.explanation if self.diagnosis else None,
            "recommended_action": (
                self.diagnosis.recommended_action if self.diagnosis else None
            ),
            "investigator": self.diagnosis.investigator if self.diagnosis else None,
            "policy_decision": (
                self.policy_decision.decision.value if self.policy_decision else None
            ),
            "policy_reasons": (
                list(self.policy_decision.reasons) if self.policy_decision else []
            ),
            "executed_remediation": self.remediation,
            "remediation_result": (
                self.remediation_result.to_dict() if self.remediation_result else None
            ),
            "verification": [
                {"name": c.name, "passed": c.passed, "detail": c.detail}
                for c in (self.verification.checks if self.verification else ())
            ],
            "detect_seconds": self.detect_seconds,
            "recovery_seconds": self.recovery_seconds,
            "human_intervention": self.human_intervention,
            "failure_reason": self.failure_reason,
            "abort_reason": self.abort_reason,
            "pre_injection_state": self.pre_injection_state,
            "injected_fault": self.injected_fault,
            "cleanup": self.cleanup.to_dict() if self.cleanup else None,
            "cleanup_acknowledgement": self.cleanup_acknowledgement,
            "timeline": [
                {"state": e.state.value, "at": e.at.isoformat(), "note": e.note}
                for e in self.timeline
            ],
        }
