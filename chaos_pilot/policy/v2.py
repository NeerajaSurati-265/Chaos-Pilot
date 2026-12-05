"""Policy v2: decisions keyed by action x environment (never by scenario).

decide(action, target, env, diagnosis) runs these checks in order; the first that applies
wins, and anything unexpected fails closed:

  1. kill switch engaged                        -> DENY
  2. env not configured                         -> DENY
  3. escalate_to_human                          -> ESCALATE (nothing is executed)
  4. action not in ALLOWED_ACTIONS              -> DENY
  5. action parameters out of bounds / missing  -> DENY
  6. blast radius exceeded                      -> DENY
  7. the (action, env) rule from rules.yaml     -> AUTO / HUMAN_APPROVAL / DENY
     (no rule = HUMAN_APPROVAL)
  8. AUTO with no diagnosis or low confidence   -> HUMAN_APPROVAL

The AI's proposal and confidence can only make a decision more cautious, never grant an
action the rules don't allow. Production can never be AUTO: load_rules() refuses it.
The v1 engine (policy/engine.py) is untouched and still drives the v1 pipeline.
"""
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping

import yaml

from chaos_pilot.core.config import ChaosPilotConfig
from chaos_pilot.incidents.models import Decision, Diagnosis, PolicyDecision
from chaos_pilot.policy.engine import DEFAULT_MIN_AUTO_CONFIDENCE, ESCALATE_ACTION

ROLLBACK = "rollback_to_previous_revision"
RESTORE_SG_RULE = "restore_security_group_rule"
FORCE_NEW_DEPLOYMENT = "force_new_deployment"
SCALE_UP = "scale_service_up"

# The only actions v2 will ever authorize. Anything else is DENY.
ALLOWED_ACTIONS: frozenset[str] = frozenset({ROLLBACK, RESTORE_SG_RULE, FORCE_NEW_DEPLOYMENT, SCALE_UP})

# Hard ceilings for scale_service_up. rules.yaml may tighten these, never loosen them.
SCALE_MAX_INCREASE = 2
SCALE_MAX_DESIRED = 6

RULE_DECISIONS = {"AUTO": Decision.AUTO, "HUMAN_APPROVAL": Decision.HUMAN_APPROVAL, "DENY": Decision.DENY}
WILDCARD_ENV = "*"
WINDOW = timedelta(hours=1)


class PolicyConfigError(Exception):
    """rules.yaml is invalid or unsafe (e.g. production set to AUTO)."""


@dataclass(frozen=True)
class ProposedAction:
    name: str
    params: Mapping = field(default_factory=dict)


@dataclass(frozen=True)
class Target:
    service: str
    incident_id: str
    cluster: str = ""


@dataclass(frozen=True)
class ScaleLimits:
    max_increase: int = SCALE_MAX_INCREASE
    max_desired: int = SCALE_MAX_DESIRED


@dataclass(frozen=True)
class PolicyRules:
    # (action, env) -> decision; env may be "*" (applies to every env without its own rule).
    rules: dict[tuple[str, str], Decision] = field(default_factory=dict)
    scale: ScaleLimits = field(default_factory=ScaleLimits)

    def lookup(self, action: str, env: str) -> Decision:
        return self.rules.get(
            (action, env), self.rules.get((action, WILDCARD_ENV), Decision.HUMAN_APPROVAL)
        )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class ActionHistory:
    """Executed actions, for blast-radius checks. In memory; a restart forgets it."""

    def __init__(self, clock: Callable[[], datetime] = _utc_now):
        self._clock = clock
        self._lock = threading.Lock()
        self._recent: deque[datetime] = deque()
        self._services: dict[str, set[str]] = {}

    def record_executed(self, incident_id: str, service: str, action: str) -> None:
        with self._lock:
            self._recent.append(self._clock())
            self._services.setdefault(incident_id, set()).add(service)

    def actions_in_last_hour(self) -> int:
        with self._lock:
            cutoff = self._clock() - WINDOW
            while self._recent and self._recent[0] <= cutoff:
                self._recent.popleft()
            return len(self._recent)

    def services_changed(self, incident_id: str) -> frozenset[str]:
        with self._lock:
            return frozenset(self._services.get(incident_id, ()))


def _fail(message: str):
    raise PolicyConfigError(message)


def load_rules(path: str | Path, config: ChaosPilotConfig) -> PolicyRules:
    """Parse and validate rules.yaml. Unsafe or unknown entries raise PolicyConfigError."""
    path = Path(path)
    if not path.exists():
        _fail(f"Policy rules file not found: {path}")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise PolicyConfigError(f"{path}: invalid YAML ({exc})") from exc
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        _fail(f"{path}: top level must be a mapping")
    unknown = set(raw) - {"version", "rules", "limits"}
    if unknown:
        _fail(f"{path}: unknown key(s) {sorted(unknown)}")

    rules: dict[tuple[str, str], Decision] = {}
    entries = raw.get("rules")
    if entries is None:
        entries = []
    if not isinstance(entries, list):
        _fail("rules must be a list")
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"action", "env", "decision"}:
            _fail(f"each rule needs exactly action, env and decision; got {entry!r}")
        action, env, decision = entry["action"], entry["env"], entry["decision"]
        if not all(isinstance(v, str) for v in (action, env, decision)):
            _fail(f"action, env and decision must be strings; got {entry!r}")
        if action not in ALLOWED_ACTIONS:
            _fail(
                f"rule for unknown action '{action}' "
                f"(allowed: {', '.join(sorted(ALLOWED_ACTIONS))})"
            )
        if env != WILDCARD_ENV and env not in config.environments:
            _fail(f"rule for unknown env '{env}' (configured: {sorted(config.environments)})")
        if decision not in RULE_DECISIONS:
            _fail(f"decision must be one of {sorted(RULE_DECISIONS)}, got {decision!r}")
        if decision == "AUTO":
            covered = (
                list(config.environments.values()) if env == WILDCARD_ENV
                else [config.environments[env]]
            )
            prod = [e.name for e in covered if e.is_prod]
            if prod or str(env).lower() in {"prod", "production"}:
                _fail(
                    f"'{action}' cannot be AUTO in production env(s) "
                    f"{prod or [env]}: production always needs human approval"
                )
        if (action, env) in rules:
            _fail(f"duplicate rule for ({action}, {env})")
        rules[(action, env)] = RULE_DECISIONS[decision]

    limits = {} if raw.get("limits") is None else raw["limits"]
    if not isinstance(limits, dict) or set(limits) - {SCALE_UP}:
        _fail(f"limits may only contain '{SCALE_UP}'")
    scale_raw = {} if limits.get(SCALE_UP) is None else limits[SCALE_UP]
    if not isinstance(scale_raw, dict) or set(scale_raw) - {"max_increase", "max_desired"}:
        _fail(f"limits.{SCALE_UP} may only contain max_increase and max_desired")
    scale = ScaleLimits(
        max_increase=_bounded(scale_raw.get("max_increase", SCALE_MAX_INCREASE),
                              "max_increase", SCALE_MAX_INCREASE),
        max_desired=_bounded(scale_raw.get("max_desired", SCALE_MAX_DESIRED),
                             "max_desired", SCALE_MAX_DESIRED),
    )
    return PolicyRules(rules, scale)


def _bounded(value, name: str, ceiling: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= ceiling:
        _fail(f"limits.{SCALE_UP}.{name} must be an integer from 1 to {ceiling}, got {value!r}")
    return value


def _deny(action: str, reason: str) -> PolicyDecision:
    return PolicyDecision(action, Decision.DENY, (reason,))


class PolicyEngine:
    """Deterministic v2 policy. Never sees a scenario name."""

    def __init__(
        self,
        rules: PolicyRules,
        config: ChaosPilotConfig,
        *,
        kill_switch,
        history: ActionHistory | None = None,
        min_auto_confidence: float = DEFAULT_MIN_AUTO_CONFIDENCE,
    ):
        self.rules = rules
        self.config = config
        self.kill_switch = kill_switch
        self.history = history or ActionHistory()
        self.min_auto_confidence = min_auto_confidence

    def decide(
        self,
        action: ProposedAction,
        target: Target,
        env: str,
        diagnosis: Diagnosis | None,
    ) -> PolicyDecision:
        name = action.name

        if self.kill_switch is None or self.kill_switch.engaged:
            reason = getattr(self.kill_switch, "reason", None) or "no kill switch wired"
            return _deny(name, f"Kill switch engaged: {reason}")

        if env not in self.config.environments:
            return _deny(name, f"Unknown environment '{env}'")

        if name == ESCALATE_ACTION:
            cause = diagnosis.likely_cause if diagnosis else "no diagnosis"
            return PolicyDecision(name, Decision.ESCALATE, (f"Human review requested: {cause}",))

        if name not in ALLOWED_ACTIONS:
            return _deny(name, f"'{name}' is not an allow-listed action")

        if not target.service or not target.incident_id:
            return _deny(name, "Target must name a service and an incident")

        if name == SCALE_UP:
            problem = self._scale_problem(action.params)
            if problem:
                return _deny(name, problem)

        limits = self.config.blast_radius
        changed = self.history.services_changed(target.incident_id)
        if target.service not in changed and len(changed) >= limits.max_services_per_incident:
            return _deny(
                name,
                f"Blast radius: incident {target.incident_id} already changed "
                f"{', '.join(sorted(changed))}; max {limits.max_services_per_incident} "
                "service(s) per incident",
            )
        recent = self.history.actions_in_last_hour()
        if recent >= limits.max_actions_per_hour:
            return _deny(
                name,
                f"Blast radius: {recent} action(s) in the last hour; "
                f"max {limits.max_actions_per_hour}",
            )

        decision = self.rules.lookup(name, env)
        env_tier = self.config.environments[env]
        if decision is Decision.DENY:
            return _deny(name, f"rules.yaml denies '{name}' in '{env}'")
        if decision is Decision.AUTO and env_tier.is_prod:
            # load_rules() already refuses this; checked again so it can never slip through.
            decision = Decision.HUMAN_APPROVAL
        if decision is Decision.HUMAN_APPROVAL:
            return PolicyDecision(
                name, Decision.HUMAN_APPROVAL,
                (f"'{name}' in '{env}' requires human approval",),
            )

        if diagnosis is None:
            return PolicyDecision(
                name, Decision.HUMAN_APPROVAL, ("No diagnosis: AUTO needs one",)
            )
        if diagnosis.confidence < self.min_auto_confidence:
            return PolicyDecision(
                name,
                Decision.HUMAN_APPROVAL,
                (
                    f"Confidence {diagnosis.confidence:.2f} is below "
                    f"{self.min_auto_confidence:.2f}",
                ),
            )
        return PolicyDecision(
            name, Decision.AUTO,
            (f"rules.yaml allows AUTO for '{name}' in '{env}'; within blast radius",),
        )

    def _scale_problem(self, params: Mapping) -> str | None:
        limits = self.rules.scale
        current, increase = params.get("current_desired"), params.get("increase")
        for label, value in (("current_desired", current), ("increase", increase)):
            if not isinstance(value, int) or isinstance(value, bool):
                return f"scale_service_up needs integer '{label}', got {value!r}"
        if current < 0:
            return f"current_desired must be >= 0, got {current}"
        if not 1 <= increase <= limits.max_increase:
            return f"scale_service_up increase {increase} is outside 1..{limits.max_increase}"
        if current + increase > limits.max_desired:
            return (
                f"scale_service_up to {current + increase} tasks exceeds max desired "
                f"count {limits.max_desired}"
            )
        return None
