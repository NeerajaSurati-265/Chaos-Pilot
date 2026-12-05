import pytest

from chaos_pilot.core.engine import ChaosEngine
from chaos_pilot.policy.engine import DEFAULT_RULES, PolicyEngine
from chaos_pilot.remediation.engine import RemediationRefused
from chaos_pilot.incidents.models import Decision, PolicyDecision

ROLLBACK = "rollback_to_previous_revision"
RESTORE = "restore_security_group_rule"


def test_default_engine_allows_the_default_rules():
    engine = ChaosEngine(task_failure=object())
    assert engine.pipeline.remediation.allowed_actions == frozenset(DEFAULT_RULES)


def test_allowed_actions_come_from_the_policy_instance_not_default_rules():
    custom = PolicyEngine(rules={RESTORE: DEFAULT_RULES[RESTORE]})
    engine = ChaosEngine(task_failure=object(), policy=custom)

    assert engine.pipeline.policy is custom
    assert engine.pipeline.remediation.allowed_actions == frozenset({RESTORE})
    with pytest.raises(RemediationRefused, match="not in allowed_actions|allow"):
        engine.pipeline.remediation.execute(
            PolicyDecision(ROLLBACK, Decision.AUTO, ("test",)), False, None
        )
