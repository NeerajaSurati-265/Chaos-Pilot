import pytest

from chaos_pilot.incidents.models import IncidentState
from tests.test_config_change import (  # noqa: F401  (fixtures)
    ALB_SG, ECS_SG, PERMISSION, clients, expect_rule, scenario,
)
from tests.test_pipeline import FakeScenario, make_pipeline, run
from tests.test_remediation_engine import FakeExecutor

RESTORE = "restore_security_group_rule"


def test_cleanup_does_not_re_add_the_rule_after_a_successful_restore(clients, scenario):
    (_, ec2_stub), _, _ = clients
    scenario.known_good_rule_captured = True
    scenario.rule_removed = True
    scenario.note_remediation(RESTORE)
    expect_rule(ec2_stub, True)  # only a describe is queued: authorize would fail the test

    assert scenario.cleanup() is None
    assert scenario.rule_removed is False


def test_cleanup_still_re_adds_when_no_successful_restore_was_noted(clients, scenario):
    (_, ec2_stub), _, _ = clients
    scenario.known_good_rule_captured = True
    scenario.rule_removed = True
    ec2_stub.add_client_error(
        "authorize_security_group_ingress", service_error_code="InvalidPermission.Duplicate"
    )

    scenario.cleanup()  # current behaviour: re-add, tolerate Duplicate
    assert scenario.rule_removed is False


def test_other_actions_do_not_mark_the_rule_restored(scenario):
    scenario.rule_removed = True
    scenario.note_remediation("rollback_to_previous_revision")
    assert scenario.rule_removed is True


class Recording(FakeScenario):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.noted = []

    def note_remediation(self, action):
        self.noted.append(action)


def test_pipeline_notes_the_action_only_after_the_executor_succeeded():
    scenario = Recording()
    run(make_pipeline(), scenario)
    assert scenario.noted == ["rollback_to_previous_revision"]


def test_pipeline_does_not_note_a_failed_or_refused_remediation():
    failing = Recording()
    pipeline = make_pipeline(executors=[FakeExecutor(execute_error=RuntimeError("boom"))])
    incident = run(pipeline, failing)
    assert incident.state is IncidentState.FAILED and failing.noted == []

    refused = Recording()
    incident = run(make_pipeline(executors=[]), refused)  # no executor registered
    assert incident.state is IncidentState.FAILED and refused.noted == []


def test_scenarios_without_the_hook_still_work():
    assert run(make_pipeline(), FakeScenario()).state is IncidentState.RESOLVED
