import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from chaos_pilot.core.config import BlastRadiusLimits, ChaosPilotConfig
from chaos_pilot.core.killswitch import KillSwitch
from chaos_pilot.incidents.models import Decision, Diagnosis
from chaos_pilot.policy.v2 import (
    ALLOWED_ACTIONS,
    FORCE_NEW_DEPLOYMENT,
    ROLLBACK,
    SCALE_UP,
    ActionHistory,
    PolicyEngine,
    PolicyRules,
    ProposedAction,
    ScaleLimits,
    Target,
)

ENVS = ("prod", "staging", "sandbox")
CONFIDENT = Diagnosis("cause", 0.95, "explanation", ROLLBACK, "llm")
UNSURE = Diagnosis("cause", 0.40, "explanation", ROLLBACK, "llm")


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


def make_engine(rules=None, config=None, switch=None, history=None):
    return PolicyEngine(
        rules or PolicyRules(),
        config or ChaosPilotConfig(),
        kill_switch=switch or KillSwitch(),
        history=history or ActionHistory(),
    )


def staging_auto(*actions):
    return PolicyRules({(a, "staging"): Decision.AUTO for a in actions})


def target(service="payments-api", incident="inc-1"):
    return Target(service=service, incident_id=incident)


def scale(current, increase):
    return ProposedAction(SCALE_UP, {"current_desired": current, "increase": increase})


def act(name):
    return ProposedAction(SCALE_UP, {"current_desired": 1, "increase": 1}) if name == SCALE_UP \
        else ProposedAction(name)


# ------------------------------------------------------------------ default + allow-list

@pytest.mark.parametrize("env", ENVS)
@pytest.mark.parametrize("action", sorted(ALLOWED_ACTIONS))
def test_default_for_every_action_in_every_env_is_human_approval(action, env):
    decision = make_engine().decide(act(action), target(), env, CONFIDENT)
    assert decision.decision is Decision.HUMAN_APPROVAL
    assert decision.action == action


def test_allow_list_is_exactly_the_four_v2_actions():
    assert ALLOWED_ACTIONS == {
        "rollback_to_previous_revision",
        "restore_security_group_rule",
        "force_new_deployment",
        "scale_service_up",
    }


@pytest.mark.parametrize(
    "name",
    ["delete_service", "terminate_instances", "revoke_security_group_ingress",
     "update_task_definition_env", "", "ROLLBACK_TO_PREVIOUS_REVISION", "iam:PassRole"],
)
def test_non_allow_listed_action_is_denied(name):
    # Even with a rules object that (wrongly) names it AUTO everywhere.
    rules = PolicyRules({(name, "*"): Decision.AUTO})
    decision = make_engine(rules).decide(ProposedAction(name), target(), "staging", CONFIDENT)
    assert decision.decision is Decision.DENY
    assert "not an allow-listed action" in decision.reasons[0]


def test_escalate_to_human_is_escalate_never_executed():
    decision = make_engine().decide(
        ProposedAction("escalate_to_human"), target(), "prod", CONFIDENT
    )
    assert decision.decision is Decision.ESCALATE


def test_unknown_environment_is_denied():
    decision = make_engine().decide(ProposedAction(ROLLBACK), target(), "qa", CONFIDENT)
    assert decision.decision is Decision.DENY
    assert "Unknown environment" in decision.reasons[0]


def test_target_without_service_or_incident_is_denied():
    engine = make_engine()
    assert engine.decide(
        ProposedAction(ROLLBACK), Target("", "inc-1"), "staging", CONFIDENT
    ).decision is Decision.DENY
    assert engine.decide(
        ProposedAction(ROLLBACK), Target("svc", ""), "staging", CONFIDENT
    ).decision is Decision.DENY


# ------------------------------------------------------------------ scale_service_up bounds

@pytest.mark.parametrize(
    "current, increase",
    [(1, 3), (0, 10), (5, 2), (6, 1), (4, 3), (1, 0), (2, -1)],
)
def test_scale_up_beyond_limits_is_denied(current, increase):
    decision = make_engine(staging_auto(SCALE_UP)).decide(
        scale(current, increase), target(), "staging", CONFIDENT
    )
    assert decision.decision is Decision.DENY


@pytest.mark.parametrize("current, increase", [(4, 2), (5, 1), (0, 2), (1, 1)])
def test_scale_up_within_limits_follows_the_rules(current, increase):
    decision = make_engine(staging_auto(SCALE_UP)).decide(
        scale(current, increase), target(), "staging", CONFIDENT
    )
    assert decision.decision is Decision.AUTO


@pytest.mark.parametrize(
    "params",
    [{}, {"increase": 1}, {"current_desired": 2}, {"current_desired": "2", "increase": 1},
     {"current_desired": 2, "increase": 1.5}, {"current_desired": True, "increase": 1},
     {"current_desired": -1, "increase": 1}],
)
def test_scale_up_with_missing_or_bad_params_is_denied(params):
    decision = make_engine(staging_auto(SCALE_UP)).decide(
        ProposedAction(SCALE_UP, params), target(), "staging", CONFIDENT
    )
    assert decision.decision is Decision.DENY


def test_tightened_scale_limits_are_enforced():
    rules = PolicyRules({(SCALE_UP, "staging"): Decision.AUTO}, ScaleLimits(1, 4))
    engine = make_engine(rules)
    assert engine.decide(scale(1, 2), target(), "staging", CONFIDENT).decision is Decision.DENY
    assert engine.decide(scale(3, 1), target(), "staging", CONFIDENT).decision is Decision.AUTO
    assert engine.decide(scale(4, 1), target(), "staging", CONFIDENT).decision is Decision.DENY


# ------------------------------------------------------------------ kill switch

@pytest.mark.parametrize("action", sorted(ALLOWED_ACTIONS))
def test_kill_switch_engaged_denies_even_auto_actions(action):
    switch = KillSwitch()
    engine = make_engine(staging_auto(*ALLOWED_ACTIONS), switch=switch)
    assert engine.decide(act(action), target(), "staging", CONFIDENT).decision is Decision.AUTO

    switch.engage("operator stop")
    decision = engine.decide(act(action), target(), "staging", CONFIDENT)
    assert decision.decision is Decision.DENY
    assert "Kill switch engaged: operator stop" in decision.reasons[0]


def test_kill_switch_beats_escalation_and_unknown_env():
    switch = KillSwitch()
    switch.engage("stop")
    engine = make_engine(switch=switch)
    for action, env in [("escalate_to_human", "prod"), (ROLLBACK, "nowhere")]:
        decision = engine.decide(ProposedAction(action), target(), env, CONFIDENT)
        assert decision.decision is Decision.DENY
        assert "Kill switch" in decision.reasons[0]


def test_released_kill_switch_allows_decisions_again():
    switch = KillSwitch()
    engine = make_engine(staging_auto(ROLLBACK), switch=switch)
    switch.engage("x")
    switch.release()
    assert engine.decide(
        ProposedAction(ROLLBACK), target(), "staging", CONFIDENT
    ).decision is Decision.AUTO


def test_missing_kill_switch_fails_closed():
    engine = PolicyEngine(PolicyRules(), ChaosPilotConfig(), kill_switch=None)
    decision = engine.decide(ProposedAction(ROLLBACK), target(), "staging", CONFIDENT)
    assert decision.decision is Decision.DENY


# ------------------------------------------------------------------ blast radius

def test_second_service_in_the_same_incident_is_denied():
    history = ActionHistory()
    engine = make_engine(staging_auto(ROLLBACK), history=history)
    history.record_executed("inc-1", "payments-api", ROLLBACK)

    same = engine.decide(ProposedAction(ROLLBACK), target("payments-api"), "staging", CONFIDENT)
    other = engine.decide(ProposedAction(ROLLBACK), target("cart-api"), "staging", CONFIDENT)
    other_incident = engine.decide(
        ProposedAction(ROLLBACK), target("cart-api", "inc-2"), "staging", CONFIDENT
    )

    assert same.decision is Decision.AUTO
    assert other.decision is Decision.DENY
    assert "max 1 service(s) per incident" in other.reasons[0]
    assert other_incident.decision is Decision.AUTO


def test_actions_per_hour_limit_is_denied_and_window_slides():
    clock = FakeClock()
    history = ActionHistory(clock=clock)
    engine = make_engine(staging_auto(FORCE_NEW_DEPLOYMENT), history=history)
    for i in range(3):
        history.record_executed(f"inc-{i}", "svc", FORCE_NEW_DEPLOYMENT)
        clock.advance(minutes=10)

    decision = engine.decide(
        ProposedAction(FORCE_NEW_DEPLOYMENT), target("svc", "inc-9"), "staging", CONFIDENT
    )
    assert decision.decision is Decision.DENY
    assert "3 action(s) in the last hour; max 3" in decision.reasons[0]

    clock.advance(minutes=31)  # the first action is now just over an hour old
    assert engine.decide(
        ProposedAction(FORCE_NEW_DEPLOYMENT), target("svc", "inc-9"), "staging", CONFIDENT
    ).decision is Decision.AUTO


def test_blast_radius_applies_to_human_approval_actions_too():
    history = ActionHistory()
    engine = make_engine(history=history)  # all HUMAN_APPROVAL
    for i in range(3):
        history.record_executed(f"inc-{i}", "svc", ROLLBACK)
    decision = engine.decide(ProposedAction(ROLLBACK), target("svc", "inc-x"), "prod", CONFIDENT)
    assert decision.decision is Decision.DENY


def test_configured_blast_radius_limits_are_used():
    config = ChaosPilotConfig(blast_radius=BlastRadiusLimits(2, 5))
    history = ActionHistory()
    engine = make_engine(staging_auto(ROLLBACK), config=config, history=history)
    history.record_executed("inc-1", "a", ROLLBACK)
    history.record_executed("inc-1", "b", ROLLBACK)
    assert engine.decide(ProposedAction(ROLLBACK), target("b"), "staging", CONFIDENT).decision \
        is Decision.AUTO
    assert engine.decide(ProposedAction(ROLLBACK), target("c"), "staging", CONFIDENT).decision \
        is Decision.DENY
    for i in range(3):
        history.record_executed(f"other-{i}", "z", ROLLBACK)
    assert engine.decide(
        ProposedAction(ROLLBACK), target("z", "other-0"), "staging", CONFIDENT
    ).decision is Decision.DENY


# ------------------------------------------------------------------ rules + confidence

def test_rule_deny_is_respected():
    rules = PolicyRules({(ROLLBACK, "prod"): Decision.DENY})
    decision = make_engine(rules).decide(ProposedAction(ROLLBACK), target(), "prod", CONFIDENT)
    assert decision.decision is Decision.DENY


def test_wildcard_rule_applies_to_envs_without_their_own_rule():
    rules = PolicyRules({
        (ROLLBACK, "*"): Decision.DENY,
        (ROLLBACK, "staging"): Decision.AUTO,
    })
    engine = make_engine(rules)
    assert engine.decide(ProposedAction(ROLLBACK), target(), "sandbox", CONFIDENT).decision \
        is Decision.DENY
    assert engine.decide(ProposedAction(ROLLBACK), target(), "staging", CONFIDENT).decision \
        is Decision.AUTO


def test_auto_in_prod_is_never_returned_even_if_rules_were_built_by_hand():
    rules = PolicyRules({(ROLLBACK, "prod"): Decision.AUTO})  # load_rules() would refuse this
    decision = make_engine(rules).decide(ProposedAction(ROLLBACK), target(), "prod", CONFIDENT)
    assert decision.decision is Decision.HUMAN_APPROVAL


def test_low_confidence_or_no_diagnosis_downgrades_auto():
    engine = make_engine(staging_auto(ROLLBACK))
    low = engine.decide(ProposedAction(ROLLBACK), target(), "staging", UNSURE)
    none = engine.decide(ProposedAction(ROLLBACK), target(), "staging", None)
    assert low.decision is Decision.HUMAN_APPROVAL
    assert "below 0.70" in low.reasons[0]
    assert none.decision is Decision.HUMAN_APPROVAL


def test_high_confidence_cannot_upgrade_human_approval():
    sure = Diagnosis("cause", 1.0, "certain", ROLLBACK, "llm")
    decision = make_engine().decide(ProposedAction(ROLLBACK), target(), "staging", sure)
    assert decision.decision is Decision.HUMAN_APPROVAL


# ------------------------------------------------------------------ blindness

SCENARIO_WORDS = re.compile(
    r"bad_deployment|bad-deployment|config_change|config-change|SCENARIO_ACTIONS"
    r"|dependency_failure|cascading",
    re.IGNORECASE,
)


@pytest.mark.parametrize("relpath", ["chaos_pilot/policy/v2.py", "chaos_pilot/policy/rules.yaml"])
def test_v2_policy_never_mentions_scenarios(relpath):
    root = Path(__file__).resolve().parent.parent
    text = (root / relpath).read_text()
    assert not SCENARIO_WORDS.search(text)


def test_decide_signature_has_no_scenario_parameter():
    import inspect

    params = list(inspect.signature(PolicyEngine.decide).parameters)
    assert params == ["self", "action", "target", "env", "diagnosis"]
