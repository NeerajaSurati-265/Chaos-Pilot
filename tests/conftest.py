import pytest

# PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 (projectcontext.md §5) stops anyio's plugin from loading
# itself; the MCP tests (async, in-memory client) need it. Module name, not the package.
pytest_plugins = ["anyio.pytest_plugin"]


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def fake_aws_environment(monkeypatch):
    # Fake credentials so stubbed clients never look up real ones: without this, botocore
    # probes the EC2 metadata service (~5 s per test) on machines with no AWS config, and
    # tests could pick up a developer's real credentials.
    for name in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/nonexistent")
    # v2 settings from a developer's shell must not leak into tests (v1 runs with them unset).
    for name in ("CHAOS_PILOT_V2", "CHAOS_PILOT_CONFIG", "CHAOS_PILOT_DATA_DIR", "CHAOS_PILOT_DRY_RUN"):
        monkeypatch.delenv(name, raising=False)
