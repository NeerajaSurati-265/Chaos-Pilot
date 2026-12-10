import textwrap
from pathlib import Path

import pytest

from chaos_pilot.core.config import (
    DEFAULT_RULES_FILE,
    BlastRadiusLimits,
    ConfigError,
    load_config,
    v2_enabled,
)

REPO = Path(__file__).resolve().parent.parent


def write(tmp_path, body: str, name="chaos-pilot.yaml"):
    path = tmp_path / name
    path.write_text(textwrap.dedent(body))
    return path


@pytest.mark.parametrize(
    "value, expected",
    [(None, False), ("false", False), ("", False), ("1", False), ("yes", False),
     ("true", True), ("TRUE", True), (" True ", True)],
)
def test_v2_flag(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("CHAOS_PILOT_V2", raising=False)
    else:
        monkeypatch.setenv("CHAOS_PILOT_V2", value)
    assert v2_enabled() is expected


def test_missing_default_file_gives_safe_defaults(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = load_config()
    assert config.source is None
    assert set(config.environments) == {"prod", "staging", "sandbox"}
    assert config.environments["prod"].is_prod
    assert not config.environments["staging"].is_prod
    assert config.chaos_targets == ()
    assert config.blast_radius == BlastRadiusLimits(1, 3)
    assert config.policy_rules == DEFAULT_RULES_FILE
    assert config.data_dir == Path(".chaos-pilot")
    assert config.audit_log_path == Path(".chaos-pilot/audit.jsonl")
    assert config.dry_run is False
    assert not (tmp_path / ".chaos-pilot").exists()  # loading creates nothing


def test_explicit_missing_path_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("CHAOS_PILOT_CONFIG", str(tmp_path / "nope.yaml"))
    with pytest.raises(ConfigError, match="not found"):
        load_config()


def test_example_file_loads_with_defaults(monkeypatch):
    config = load_config(REPO / "chaos-pilot.example.yaml")
    assert config.blast_radius == BlastRadiusLimits(1, 3)
    assert config.chaos_targets == ()
    assert config.policy_rules == DEFAULT_RULES_FILE
    staging = config.environments["staging"]
    assert staging.cluster == "shopease-staging"
    assert staging.services == ("frontend", "catalog-api", "cart-api", "checkout-api",
                                "payments-api")
    assert config.environments["sandbox"].cluster is None


def test_environment_evidence_keys(tmp_path):
    path = tmp_path / "chaos-pilot.yaml"
    path.write_text(
        "environments:\n"
        "  staging: {tier: staging, cluster: shopease-staging, region: eu-west-1,\n"
        "            services: [cart-api, payments-api]}\n"
        "  lab: {tier: sandbox}\n"
    )
    config = load_config(path)
    env = config.environments["staging"]
    assert (env.cluster, env.services, env.region) == (
        "shopease-staging", ("cart-api", "payments-api"), "eu-west-1")
    lab = config.environments["lab"]
    assert (lab.cluster, lab.services, lab.region) == (None, (), None)


def test_full_config_is_parsed_relative_to_the_file(tmp_path):
    path = write(tmp_path, """
    environments:
      prod: {tier: prod}
      staging: {tier: staging}
      lab: {tier: sandbox}
    chaos:
      targets:
        - {env: staging, service: payments-api}
        - {env: lab, service: cart-api}
    blast_radius:
      max_services_per_incident: 3
      max_actions_per_hour: 10
    policy_rules: rules/custom.yaml
    data_dir: state
    dry_run: true
    """)
    config = load_config(path)
    assert config.environments["lab"].tier == "sandbox"
    assert [(t.env, t.service) for t in config.chaos_targets] == [
        ("staging", "payments-api"), ("lab", "cart-api"),
    ]
    assert config.blast_radius == BlastRadiusLimits(3, 10)
    assert config.policy_rules == tmp_path / "rules/custom.yaml"
    assert config.data_dir == tmp_path / "state"
    assert config.dry_run is True


@pytest.mark.parametrize(
    "body, message",
    [
        ("environments: [\n", "invalid YAML"),
        ("- a\n- b\n", "mapping"),
        ("unknown_key: 1\n", "Unknown config key"),
        ("environments:\n  prod: {tier: live}\n", "tier"),
        ("environments:\n  qa: {}\n", "tier"),
        ("environments:\n  prod: {tier: prod, colour: x}\n", "unknown key"),
        ("environments:\n  prod: {tier: prod, cluster: 5}\n", "cluster"),
        ("environments:\n  prod: {tier: prod, cluster: ''}\n", "cluster"),
        ("environments:\n  prod: {tier: prod, region: [x]}\n", "region"),
        ("environments:\n  prod: {tier: prod, services: frontend}\n", "services"),
        ("environments:\n  prod: {tier: prod, services: [a, a]}\n", "services"),
        ("environments:\n  prod: {tier: prod, services: ['', b]}\n", "services"),
        ("chaos:\n  targets:\n    - {env: prod, service: payments-api}\n", "production"),
        ("environments:\n  production: {tier: staging}\n"
         "chaos:\n  targets:\n    - {env: production, service: x}\n", "production"),
        ("chaos:\n  targets:\n    - {env: qa, service: x}\n", "not configured"),
        ("chaos:\n  targets:\n    - {service: x}\n", "env"),
        ("chaos:\n  everything: true\n", "unknown key"),
        ("chaos: []\n", "chaos must be a mapping"),
        ("chaos:\n  targets: {}\n", "chaos.targets must be a list"),
        ("chaos:\n  targets:\n    - {env: [staging], service: x}\n", "strings"),
        ("blast_radius: 0\n", "blast_radius must be a mapping"),
        ("environments: {}\n", "non-empty"),
        ("dry_run: maybe\n", "dry_run"),
        ("data_dir: 5\n", "data_dir"),
    ],
)
def test_invalid_config_raises(tmp_path, body, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, body))


@pytest.mark.parametrize(
    "key, value, ok",
    [
        ("max_services_per_incident", 1, True),
        ("max_services_per_incident", 3, True),
        ("max_services_per_incident", 4, False),
        ("max_services_per_incident", 0, False),
        ("max_services_per_incident", "true", False),
        ("max_services_per_incident", "2", False),
        ("max_actions_per_hour", 10, True),
        ("max_actions_per_hour", 11, False),
        ("max_actions_per_hour", 0, False),
        ("max_actions_per_hour", -3, False),
        ("max_actions_per_hour", "true", False),
        ("max_actions_per_hour", 2.5, False),
    ],
)
def test_blast_radius_caps(tmp_path, key, value, ok):
    rendered = value if value != "true" else "true"  # YAML true = a boolean
    rendered = f'"{value}"' if value == "2" else rendered
    path = write(tmp_path, f"blast_radius:\n  {key}: {rendered}\n")
    if ok:
        assert getattr(load_config(path).blast_radius, key) == value
    else:
        with pytest.raises(ConfigError, match=key):
            load_config(path)


def test_env_overrides(tmp_path, monkeypatch):
    path = write(tmp_path, "data_dir: from-file\ndry_run: true\n")
    monkeypatch.setenv("CHAOS_PILOT_CONFIG", str(path))
    monkeypatch.setenv("CHAOS_PILOT_DATA_DIR", str(tmp_path / "from-env"))
    monkeypatch.setenv("CHAOS_PILOT_DRY_RUN", "false")
    config = load_config()
    assert config.source == path
    assert config.data_dir == tmp_path / "from-env"
    assert config.dry_run is False


def test_empty_file_gives_defaults(tmp_path):
    config = load_config(write(tmp_path, ""))
    assert config.blast_radius == BlastRadiusLimits(1, 3)


# ---- agent settings (v2 M4) --------------------------------------------------------------------

def test_agent_defaults(tmp_path, monkeypatch):
    monkeypatch.delenv("CHAOS_PILOT_LLM_MODEL", raising=False)
    agent = load_config(write(tmp_path, "dry_run: false\n")).agent
    assert (agent.model, agent.effort, agent.max_tool_calls, agent.max_seconds,
            agent.max_tokens, agent.min_fix_confidence) == (
        "claude-opus-5-5", "high", 15, 180, 300_000, 0.6)


def test_agent_model_from_env_unless_set_in_yaml(tmp_path, monkeypatch):
    monkeypatch.setenv("CHAOS_PILOT_LLM_MODEL", "claude-sonnet-5-5")
    assert load_config(write(tmp_path, "dry_run: false\n")).agent.model == "claude-sonnet-5-5"
    path = write(tmp_path, "agent:\n  model: claude-haiku-5-5\n  max_tokens: 50000\n")
    agent = load_config(path).agent
    assert agent.model == "claude-haiku-5-5" and agent.max_tokens == 50_000


def test_example_file_agent_section():
    agent = load_config(REPO / "chaos-pilot.example.yaml").agent
    assert agent.max_tool_calls == 15 and agent.effort == "high"


@pytest.mark.parametrize("body, message", [
    ("agent: 5\n", "agent must be a mapping"),
    ("agent:\n  colour: red\n", "unknown key"),
    ("agent:\n  model: ''\n", "agent.model"),
    ("agent:\n  effort: extreme\n", "agent.effort"),
    ("agent:\n  max_tool_calls: 31\n", "agent.max_tool_calls"),
    ("agent:\n  max_tool_calls: true\n", "agent.max_tool_calls"),
    ("agent:\n  max_seconds: 5\n", "agent.max_seconds"),
    ("agent:\n  max_tokens: 1000\n", "agent.max_tokens"),
    ("agent:\n  min_fix_confidence: 1.5\n", "min_fix_confidence"),
])
def test_invalid_agent_settings(tmp_path, body, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, body))


def test_verify_defaults_and_example_file(tmp_path):
    verify = load_config(write(tmp_path, "dry_run: false\n")).verify
    assert (verify.hold_seconds, verify.poll_seconds, verify.timeout_seconds,
            verify.max_5xx) == (180, 30, 600, 5)
    assert load_config(REPO / "chaos-pilot.example.yaml").verify == verify


@pytest.mark.parametrize("body, message", [
    ("verify: []\n", "verify must be a mapping"),
    ("verify:\n  hold: 3\n", "unknown key"),
    ("verify:\n  poll_seconds: 1\n", "verify.poll_seconds"),
    ("verify:\n  max_5xx: -1\n", "verify.max_5xx"),
    ("verify:\n  hold_seconds: 700\n", "less than verify.timeout_seconds"),
])
def test_invalid_verify_settings(tmp_path, body, message):
    with pytest.raises(ConfigError, match=message):
        load_config(write(tmp_path, body))
