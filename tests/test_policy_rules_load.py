import textwrap

import pytest

from chaos_pilot.core.config import DEFAULT_RULES_FILE, ChaosPilotConfig, Environment
from chaos_pilot.incidents.models import Decision
from chaos_pilot.policy.v2 import PolicyConfigError, ScaleLimits, load_rules


def write(tmp_path, body: str):
    path = tmp_path / "rules.yaml"
    path.write_text(textwrap.dedent(body))
    return path


def rule(action, env, decision):
    return f"""
    rules:
      - action: {action}
        env: "{env}"
        decision: {decision}
    """


def test_shipped_rules_file_loads_and_is_all_default():
    rules = load_rules(DEFAULT_RULES_FILE, ChaosPilotConfig())
    assert rules.rules == {}
    assert rules.scale == ScaleLimits(2, 6)


@pytest.mark.parametrize("env", ["prod", "*"])
def test_prod_set_to_auto_is_a_load_error(tmp_path, env):
    path = write(tmp_path, rule("rollback_to_previous_revision", env, "AUTO"))
    with pytest.raises(PolicyConfigError, match="cannot be AUTO in production"):
        load_rules(path, ChaosPilotConfig())


def test_env_named_production_is_prod_whatever_its_tier(tmp_path):
    config = ChaosPilotConfig(environments={
        "production": Environment("production", "staging"),
        "staging": Environment("staging", "staging"),
    })
    path = write(tmp_path, rule("force_new_deployment", "production", "AUTO"))
    with pytest.raises(PolicyConfigError, match="production"):
        load_rules(path, config)


def test_custom_env_with_prod_tier_cannot_be_auto(tmp_path):
    config = ChaosPilotConfig(environments={"live-eu": Environment("live-eu", "prod")})
    path = write(tmp_path, rule("scale_service_up", "live-eu", "AUTO"))
    with pytest.raises(PolicyConfigError, match="live-eu"):
        load_rules(path, config)


def test_prod_may_be_human_approval_or_deny(tmp_path):
    path = write(tmp_path, """
    rules:
      - {action: rollback_to_previous_revision, env: prod, decision: HUMAN_APPROVAL}
      - {action: restore_security_group_rule, env: prod, decision: DENY}
    """)
    rules = load_rules(path, ChaosPilotConfig())
    assert rules.lookup("rollback_to_previous_revision", "prod") is Decision.HUMAN_APPROVAL
    assert rules.lookup("restore_security_group_rule", "prod") is Decision.DENY


def test_staging_auto_loads(tmp_path):
    path = write(tmp_path, rule("force_new_deployment", "staging", "AUTO"))
    rules = load_rules(path, ChaosPilotConfig())
    assert rules.lookup("force_new_deployment", "staging") is Decision.AUTO
    assert rules.lookup("force_new_deployment", "sandbox") is Decision.HUMAN_APPROVAL


@pytest.mark.parametrize(
    "body, message",
    [
        (rule("delete_service", "staging", "AUTO"), "unknown action"),
        (rule("rollback_to_previous_revision", "qa", "AUTO"), "unknown env"),
        (rule("rollback_to_previous_revision", "staging", "YES"), "decision must be"),
        ("rules:\n  - {action: force_new_deployment, env: staging}\n", "exactly action"),
        ("rules:\n  - {action: force_new_deployment, env: staging, decision: AUTO}\n"
         "  - {action: force_new_deployment, env: staging, decision: DENY}\n", "duplicate"),
        ("rules: {}\n", "must be a list"),
        ("rules:\n  - {action: [a], env: staging, decision: AUTO}\n", "must be strings"),
        ("[]\n", "top level must be a mapping"),
        ("limits: []\n", "may only contain"),
        ("limits:\n  scale_service_up: 0\n", "may only contain"),
        ("surprise: 1\n", "unknown key"),
        ("rules: [\n", "invalid YAML"),
        ("limits:\n  scale_service_up:\n    max_increase: 3\n", "max_increase"),
        ("limits:\n  scale_service_up:\n    max_desired: 7\n", "max_desired"),
        ("limits:\n  scale_service_up:\n    max_desired: 0\n", "max_desired"),
        ("limits:\n  scale_service_up:\n    max_increase: true\n", "max_increase"),
        ("limits:\n  force_new_deployment: {}\n", "may only contain"),
    ],
)
def test_invalid_rules_are_load_errors(tmp_path, body, message):
    path = write(tmp_path, body)
    with pytest.raises(PolicyConfigError, match=message):
        load_rules(path, ChaosPilotConfig())


def test_missing_rules_file_is_an_error(tmp_path):
    with pytest.raises(PolicyConfigError, match="not found"):
        load_rules(tmp_path / "nope.yaml", ChaosPilotConfig())


def test_scale_limits_can_be_tightened(tmp_path):
    path = write(tmp_path, "limits:\n  scale_service_up:\n    max_increase: 1\n    max_desired: 4\n")
    assert load_rules(path, ChaosPilotConfig()).scale == ScaleLimits(1, 4)
