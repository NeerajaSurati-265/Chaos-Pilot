"""CHAOS_PILOT_V2: off = v1 exactly as before; on = v2 safety built and validated at startup,
while the v1 pipeline keeps the v1 policy (owner decision for M1)."""
import textwrap

import pytest

import chaos_pilot.core.config as config_module
from chaos_pilot.audit.log import AuditLog
from chaos_pilot.core.config import ConfigError
from chaos_pilot.core.engine import ChaosEngine
from chaos_pilot.incidents.models import Decision, Diagnosis
from chaos_pilot.policy import v2
from chaos_pilot.policy.engine import DEFAULT_RULES, PolicyEngine
from chaos_pilot.policy.v2 import PolicyConfigError, ProposedAction, Target

ROLLBACK = "rollback_to_previous_revision"
RESTORE = "restore_security_group_rule"


def diagnosis(action, confidence=0.9):
    return Diagnosis("cause", confidence, "why", action)


V1_TABLE = [
    # (action, scenario, experiments_enabled, confidence, expected)
    (ROLLBACK, "bad_deployment", True, 0.9, Decision.AUTO),
    (ROLLBACK, "bad_deployment", True, 0.5, Decision.HUMAN_APPROVAL),
    (RESTORE, "config_change", True, 0.9, Decision.HUMAN_APPROVAL),
    (ROLLBACK, "config_change", True, 0.9, Decision.DENY),
    (RESTORE, "bad_deployment", True, 0.9, Decision.DENY),
    (ROLLBACK, "unknown_scenario", True, 0.9, Decision.DENY),
    ("delete_everything", "bad_deployment", True, 0.9, Decision.DENY),
    ("escalate_to_human", "config_change", True, 0.9, Decision.ESCALATE),
    (ROLLBACK, "bad_deployment", False, 0.9, Decision.DENY),
]


@pytest.fixture
def no_v2_loading(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("v2 config must not be loaded while the flag is off")

    monkeypatch.setattr("chaos_pilot.core.engine.build_v2_safety", boom)
    monkeypatch.setattr(config_module, "load_config", boom)


@pytest.mark.parametrize("flag", [None, "false", "0", "no"])
def test_flag_off_builds_nothing_v2_and_keeps_v1_wiring(monkeypatch, no_v2_loading, flag):
    if flag is not None:
        monkeypatch.setenv("CHAOS_PILOT_V2", flag)
    engine = ChaosEngine(task_failure=object())
    assert engine.v2 is None
    assert type(engine.pipeline.policy) is PolicyEngine
    assert engine.pipeline.remediation.allowed_actions == frozenset(DEFAULT_RULES)


@pytest.mark.parametrize("flag", [None, "true"])
@pytest.mark.parametrize("action, scenario, enabled, confidence, expected", V1_TABLE)
def test_v1_policy_decisions_are_unchanged_by_the_flag(
    monkeypatch, tmp_path, flag, action, scenario, enabled, confidence, expected
):
    monkeypatch.chdir(tmp_path)
    if flag:
        monkeypatch.setenv("CHAOS_PILOT_V2", flag)
    engine = ChaosEngine(task_failure=object())
    decision = engine.pipeline.policy.decide(
        diagnosis(action, confidence), enabled, scenario=scenario
    )
    assert decision.decision is expected


@pytest.fixture
def v2_on(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)  # no chaos-pilot.yaml here: defaults
    monkeypatch.setenv("CHAOS_PILOT_V2", "true")
    monkeypatch.setenv("CHAOS_PILOT_DATA_DIR", str(tmp_path / "data"))
    return tmp_path


def test_flag_on_builds_v2_sharing_the_kill_switch_without_touching_v1(v2_on):
    engine = ChaosEngine(task_failure=object())

    assert type(engine.pipeline.policy) is PolicyEngine          # v1 still drives the pipeline
    assert engine.pipeline.remediation.allowed_actions == frozenset(DEFAULT_RULES)
    assert isinstance(engine.v2.policy, v2.PolicyEngine)
    assert isinstance(engine.v2.audit, AuditLog)
    assert engine.v2.policy.kill_switch is engine.kill_switch
    assert engine.v2.policy.history is engine.v2.history
    assert engine.v2.audit.path == v2_on / "data" / "audit.jsonl"
    assert not (v2_on / "data").exists()                          # startup writes nothing

    action, target = ProposedAction(ROLLBACK), Target("payments-api", "inc-1")
    assert engine.v2.policy.decide(action, target, "staging", None).decision \
        is Decision.HUMAN_APPROVAL
    engine.kill_switch.engage("test")
    assert engine.v2.policy.decide(action, target, "staging", None).decision is Decision.DENY


def test_flag_on_respects_a_custom_v1_policy_argument(v2_on):
    custom = PolicyEngine(rules={RESTORE: DEFAULT_RULES[RESTORE]})
    engine = ChaosEngine(task_failure=object(), policy=custom)
    assert engine.pipeline.policy is custom
    assert engine.pipeline.remediation.allowed_actions == frozenset({RESTORE})
    assert engine.v2 is not None


def test_flag_on_keeps_the_cleanup_gate(v2_on):
    engine = ChaosEngine(task_failure=object())
    assert engine.cleanup_gate() == {"blocked": False, "incident_id": None, "reason": None}
    assert "v2" not in engine.get_status()


def test_flag_on_with_prod_auto_rules_refuses_to_start(v2_on):
    rules = v2_on / "rules.yaml"
    rules.write_text(textwrap.dedent("""
        rules:
          - {action: force_new_deployment, env: prod, decision: AUTO}
    """))
    (v2_on / "chaos-pilot.yaml").write_text("policy_rules: rules.yaml\n")
    with pytest.raises(PolicyConfigError, match="cannot be AUTO in production"):
        ChaosEngine(task_failure=object())


def test_flag_on_with_bad_config_refuses_to_start(v2_on):
    (v2_on / "chaos-pilot.yaml").write_text("blast_radius:\n  max_actions_per_hour: 50\n")
    with pytest.raises(ConfigError, match="max_actions_per_hour"):
        ChaosEngine(task_failure=object())


def test_flag_off_ignores_a_broken_config_file(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "chaos-pilot.yaml").write_text("this: [is broken\n")
    engine = ChaosEngine(task_failure=object())
    assert engine.v2 is None
