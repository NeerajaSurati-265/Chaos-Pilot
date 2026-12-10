from datetime import timedelta

import pytest

from chaos_pilot.core.config import ChaosPilotConfig, Environment
from chaos_pilot.evidence.errors import EvidenceError
from chaos_pilot.evidence.scope import Scope, ScopeError
from tests.evidence.conftest import END


def _config(**envs):
    return ChaosPilotConfig(environments=envs)


def test_from_config_fixes_the_window_from_the_clock():
    config = _config(staging=Environment("staging", "staging", "shopease-staging",
                                         ("cart-api", "payments-api"), "eu-west-1"))
    scope = Scope.from_config(config, "staging", minutes=30, clock=lambda: END)
    assert scope.cluster == "shopease-staging" and scope.region == "eu-west-1"
    assert scope.services == ("cart-api", "payments-api")
    assert scope.window_end == END and scope.window_start == END - timedelta(minutes=30)
    assert scope.since(10) == END - timedelta(minutes=10)


def test_region_defaults_to_the_resolved_region(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
    config = _config(staging=Environment("staging", "staging", "c", ("a",)))
    assert Scope.from_config(config, "staging", clock=lambda: END).region == "us-east-2"


@pytest.mark.parametrize("envs, env, message", [
    ({}, "staging", "Unknown environment"),
    ({"staging": Environment("staging", "staging")}, "staging", "no cluster"),
    ({"staging": Environment("staging", "staging", "c")}, "staging", "no services"),
])
def test_unusable_environments_are_refused(envs, env, message):
    with pytest.raises(ScopeError, match=message):
        Scope.from_config(ChaosPilotConfig(environments=envs), env, clock=lambda: END)


def test_require_service(scope):
    assert scope.require_service("cart-api") == "cart-api"
    with pytest.raises(EvidenceError) as info:
        scope.require_service("billing-api")
    assert info.value.code == "OutOfScope" and "cart-api" in info.value.hint
