"""Shared fixtures for the evidence tool tests.

Clients are real boto3 clients with a botocore Stubber attached. Retries are OFF in tests:
total_max_attempts=1 (in botocore, max_attempts counts *retries*, so max_attempts=1 would
still retry once). One queued error is exactly one call. Production clients
(core/aws.make_client) keep standard retries (max_attempts 3 = 4 attempts in total).
time.sleep fails any test that calls it. Every queued response must be used by the end of
the test.
"""
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from botocore.config import Config
from botocore.stub import Stubber

from chaos_pilot.audit.log import AuditLog
from chaos_pilot.core.aws import AWS_CONFIG
from chaos_pilot.evidence.client import ReadOnlyAws
from chaos_pilot.evidence.scope import Scope
from chaos_pilot.evidence.tools import run_tool

REGION = "ap-south-1"
CLUSTER = "shopease-staging"
SERVICES = ("frontend", "catalog-api", "cart-api", "checkout-api", "payments-api")
END = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
TEST_CLIENT_CONFIG = AWS_CONFIG.merge(Config(retries={"total_max_attempts": 1, "mode": "standard"}))


class Stubs:
    def __init__(self):
        self.clients: dict[tuple[str, str], tuple[object, Stubber]] = {}
        self.created: list[tuple[str, str]] = []

    def _get(self, service: str, region: str = REGION):
        key = (service, region)
        if key not in self.clients:
            client = boto3.client(service, region_name=region, config=TEST_CLIENT_CONFIG)
            stub = Stubber(client)
            stub.activate()
            self.clients[key] = (client, stub)
        return self.clients[key]

    def factory(self, service: str, region: str):
        self.created.append((service, region))
        return self._get(service, region)[0]

    def add(self, service: str, operation: str, response: dict, expected=None, region=REGION):
        self._get(service, region)[1].add_response(operation, response, expected)

    def error(self, service: str, operation: str, code: str, message: str = "nope",
              status: int = 400, region=REGION):
        self._get(service, region)[1].add_client_error(
            operation, service_error_code=code, service_message=message, http_status_code=status)

    def assert_done(self):
        for (service, region), (_, stub) in self.clients.items():
            stub.assert_no_pending_responses()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("evidence tests must never sleep (retries must be off)")
    monkeypatch.setattr("time.sleep", refuse)


@pytest.fixture
def stubs():
    s = Stubs()
    yield s
    s.assert_done()


@pytest.fixture
def scope():
    return Scope(env="staging", region=REGION, cluster=CLUSTER, services=SERVICES,
                 window_start=END - timedelta(minutes=60), window_end=END)


@pytest.fixture
def aws(stubs):
    return ReadOnlyAws(REGION, client_factory=stubs.factory)


@pytest.fixture
def audit(tmp_path):
    return AuditLog(tmp_path / "audit.jsonl")


@pytest.fixture
def run(scope, aws, audit):
    def _run(name, args=None):
        return run_tool(name, args, scope, aws=aws, audit=audit, clock=lambda: END,
                        timer=iter(range(0, 10_000, 5)).__next__)
    return _run
