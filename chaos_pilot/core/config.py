"""v2 feature flag and the optional chaos-pilot.yaml config.

CHAOS_PILOT_V2=true turns on the v2 safety components (see core/engine.py). Unset, "false"
or any other value means off, and then nothing in this module is read by the v1 app.

chaos-pilot.yaml is optional: a missing file gives the safe defaults below. A file that is
present but malformed, has an unknown key or a value of the wrong type raises ConfigError:
bad safety config fails loudly instead of being silently replaced by defaults.
See chaos-pilot.example.yaml for every key.
"""
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_CONFIG_FILE = "chaos-pilot.yaml"
DEFAULT_DATA_DIR = ".chaos-pilot"
DEFAULT_RULES_FILE = Path(__file__).resolve().parent.parent / "policy" / "rules.yaml"

TIERS = ("prod", "staging", "sandbox")
# Names that always count as production, whatever tier the config gives them.
PROD_NAMES = frozenset({"prod", "production"})

# Blast-radius bounds: (default, max). Owner decision: configurable but capped.
MAX_SERVICES_PER_INCIDENT = (1, 3)
MAX_ACTIONS_PER_HOUR = (3, 10)


class ConfigError(Exception):
    """chaos-pilot.yaml is present but invalid."""


def v2_enabled() -> bool:
    return os.getenv("CHAOS_PILOT_V2", "false").strip().lower() == "true"


@dataclass(frozen=True)
class Environment:
    name: str
    tier: str
    # Where the services of this environment run (read by the v2 evidence tools, M3).
    # No cluster = the environment cannot be investigated.
    cluster: str | None = None
    services: tuple[str, ...] = ()
    region: str | None = None  # None = core/aws.resolved_region()

    @property
    def is_prod(self) -> bool:
        return self.tier == "prod" or self.name.lower() in PROD_NAMES


@dataclass(frozen=True)
class ChaosTarget:
    env: str
    service: str


@dataclass(frozen=True)
class BlastRadiusLimits:
    max_services_per_incident: int = MAX_SERVICES_PER_INCIDENT[0]
    max_actions_per_hour: int = MAX_ACTIONS_PER_HOUR[0]


DEFAULT_LLM_MODEL = "claude-opus-5-5"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# Agent budget bounds: (default, min, max).
AGENT_MAX_TOOL_CALLS = (15, 1, 30)
AGENT_MAX_SECONDS = (180, 10, 900)
AGENT_MAX_TOKENS = (300_000, 10_000, 2_000_000)


# Recovery verification bounds (v2 M5): (default, min, max).
VERIFY_HOLD_SECONDS = (180, 0, 1800)
VERIFY_POLL_SECONDS = (30, 5, 300)
VERIFY_TIMEOUT_SECONDS = (600, 60, 3600)
VERIFY_MAX_5XX = (5, 0, 100_000)


def default_llm_model() -> str:
    return os.getenv("CHAOS_PILOT_LLM_MODEL") or DEFAULT_LLM_MODEL


@dataclass(frozen=True)
class AgentSettings:
    """The v2 investigation agent (M4): model and per-incident budgets."""
    model: str = field(default_factory=default_llm_model)
    effort: str = "high"
    max_tool_calls: int = AGENT_MAX_TOOL_CALLS[0]
    max_seconds: int = AGENT_MAX_SECONDS[0]
    max_tokens: int = AGENT_MAX_TOKENS[0]  # input + output tokens per incident
    min_fix_confidence: float = 0.6


@dataclass(frozen=True)
class VerifySettings:
    """Recovery checks after a v2 fix (M5): all must hold for hold_seconds, checked every
    poll_seconds, giving up after timeout_seconds."""
    hold_seconds: int = VERIFY_HOLD_SECONDS[0]
    poll_seconds: int = VERIFY_POLL_SECONDS[0]
    timeout_seconds: int = VERIFY_TIMEOUT_SECONDS[0]
    max_5xx: int = VERIFY_MAX_5XX[0]  # ALB target 5xx per check window


def _default_environments() -> dict[str, Environment]:
    return {name: Environment(name, name) for name in TIERS}


@dataclass(frozen=True)
class ChaosPilotConfig:
    environments: dict[str, Environment] = field(default_factory=_default_environments)
    chaos_targets: tuple[ChaosTarget, ...] = ()
    blast_radius: BlastRadiusLimits = field(default_factory=BlastRadiusLimits)
    policy_rules: Path = DEFAULT_RULES_FILE
    data_dir: Path = Path(DEFAULT_DATA_DIR)
    dry_run: bool = False
    agent: AgentSettings = field(default_factory=AgentSettings)
    verify: VerifySettings = field(default_factory=VerifySettings)
    source: Path | None = None  # file it was loaded from; None = defaults

    @property
    def audit_log_path(self) -> Path:
        return self.data_dir / "audit.jsonl"


_TOP_KEYS = {"environments", "chaos", "blast_radius", "policy_rules", "data_dir", "dry_run",
             "agent", "verify"}


def _require(cond: bool, message: str):
    if not cond:
        raise ConfigError(message)


def _int_in_range(value, name: str, bounds: tuple[int, int]) -> int:
    # bool is an int subclass; "true" must not become 1.
    _require(
        isinstance(value, int) and not isinstance(value, bool),
        f"blast_radius.{name} must be an integer, got {value!r}",
    )
    _require(
        1 <= value <= bounds[1],
        f"blast_radius.{name} must be between 1 and {bounds[1]}, got {value}",
    )
    return value


def _agent_int(raw: dict, key: str, bounds: tuple[int, int, int], section: str = "agent") -> int:
    value = raw.get(key, bounds[0])
    _require(isinstance(value, int) and not isinstance(value, bool),
             f"{section}.{key} must be an integer, got {value!r}")
    _require(bounds[1] <= value <= bounds[2],
             f"{section}.{key} must be between {bounds[1]} and {bounds[2]}, got {value}")
    return value


def _verify_settings(raw: dict) -> VerifySettings:
    verify = _section(raw, "verify", {})
    _require(isinstance(verify, dict), "verify must be a mapping")
    extra = set(verify) - {"hold_seconds", "poll_seconds", "timeout_seconds", "max_5xx"}
    _require(not extra, f"verify: unknown key(s) {sorted(extra)}")
    settings = VerifySettings(
        hold_seconds=_agent_int(verify, "hold_seconds", VERIFY_HOLD_SECONDS, "verify"),
        poll_seconds=_agent_int(verify, "poll_seconds", VERIFY_POLL_SECONDS, "verify"),
        timeout_seconds=_agent_int(verify, "timeout_seconds", VERIFY_TIMEOUT_SECONDS, "verify"),
        max_5xx=_agent_int(verify, "max_5xx", VERIFY_MAX_5XX, "verify"),
    )
    _require(settings.hold_seconds < settings.timeout_seconds,
             "verify.hold_seconds must be less than verify.timeout_seconds")
    return settings


def _agent_settings(raw: dict) -> AgentSettings:
    agent = _section(raw, "agent", {})
    _require(isinstance(agent, dict), "agent must be a mapping")
    extra = set(agent) - {"model", "effort", "max_tool_calls", "max_seconds", "max_tokens",
                          "min_fix_confidence"}
    _require(not extra, f"agent: unknown key(s) {sorted(extra)}")
    model = agent.get("model")
    if model is None:
        model = default_llm_model()
    _require(isinstance(model, str) and model.strip(), "agent.model must be a non-empty string")
    effort = agent.get("effort", "high")
    _require(effort in EFFORTS, f"agent.effort must be one of {EFFORTS}, got {effort!r}")
    floor = agent.get("min_fix_confidence", 0.6)
    _require(isinstance(floor, (int, float)) and not isinstance(floor, bool) and 0 <= floor <= 1,
             f"agent.min_fix_confidence must be a number from 0 to 1, got {floor!r}")
    return AgentSettings(
        model=model.strip(),
        effort=effort,
        max_tool_calls=_agent_int(agent, "max_tool_calls", AGENT_MAX_TOOL_CALLS),
        max_seconds=_agent_int(agent, "max_seconds", AGENT_MAX_SECONDS),
        max_tokens=_agent_int(agent, "max_tokens", AGENT_MAX_TOKENS),
        min_fix_confidence=float(floor),
    )


def _section(raw: dict, key: str, empty):
    """raw[key], or `empty` if absent or null. Any other falsy value (0, "", []) is kept so
    the type check that follows rejects it instead of silently defaulting."""
    value = raw.get(key)
    return empty if value is None else value


def _env_flag(name: str) -> bool | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    return raw.strip().lower() == "true"


def load_config(path: str | Path | None = None) -> ChaosPilotConfig:
    """Load chaos-pilot.yaml: argument, else CHAOS_PILOT_CONFIG, else ./chaos-pilot.yaml."""
    explicit = path or os.getenv("CHAOS_PILOT_CONFIG")
    file = Path(explicit) if explicit else Path(DEFAULT_CONFIG_FILE)
    if explicit and not file.exists():
        # A path someone named on purpose must exist; only the implicit default may be absent.
        raise ConfigError(f"Config file not found: {file}")

    raw: dict = {}
    source = None
    if file.exists():
        source = file
        try:
            loaded = yaml.safe_load(file.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ConfigError(f"{file}: invalid YAML ({exc})") from exc
        if loaded is None:
            loaded = {}
        _require(isinstance(loaded, dict), f"{file}: top level must be a mapping")
        raw = loaded
    unknown = set(raw) - _TOP_KEYS
    _require(not unknown, f"Unknown config key(s): {', '.join(sorted(unknown))}")
    base = file.parent if source else Path(".")

    environments = _default_environments()
    if "environments" in raw:
        envs = raw["environments"]
        _require(isinstance(envs, dict) and envs, "environments must be a non-empty mapping")
        environments = {}
        for name, spec in envs.items():
            _require(isinstance(name, str) and name, "environment names must be strings")
            _require(name != "*", "'*' is not a valid environment name")
            spec = {} if spec is None else spec
            _require(isinstance(spec, dict), f"environments.{name} must be a mapping")
            extra = set(spec) - {"tier", "cluster", "services", "region"}
            _require(not extra, f"environments.{name}: unknown key(s) {sorted(extra)}")
            tier = spec.get("tier", name if name in TIERS else None)
            _require(tier in TIERS, f"environments.{name}.tier must be one of {TIERS}")
            cluster = spec.get("cluster")
            _require(cluster is None or (isinstance(cluster, str) and cluster),
                     f"environments.{name}.cluster must be a non-empty string")
            region = spec.get("region")
            _require(region is None or (isinstance(region, str) and region),
                     f"environments.{name}.region must be a non-empty string")
            services = _section(spec, "services", [])
            _require(
                isinstance(services, list)
                and all(isinstance(s, str) and s for s in services)
                and len(set(services)) == len(services),
                f"environments.{name}.services must be a list of distinct non-empty strings",
            )
            environments[name] = Environment(name, tier, cluster, tuple(services), region)

    targets: list[ChaosTarget] = []
    chaos = _section(raw, "chaos", {})
    _require(isinstance(chaos, dict), "chaos must be a mapping")
    extra = set(chaos) - {"targets"}
    _require(not extra, f"chaos: unknown key(s) {sorted(extra)}")
    chaos_targets = _section(chaos, "targets", [])
    _require(isinstance(chaos_targets, list), "chaos.targets must be a list")
    for item in chaos_targets:
        _require(
            isinstance(item, dict) and set(item) == {"env", "service"}
            and all(isinstance(v, str) for v in item.values()),
            f"chaos.targets entries need exactly 'env' and 'service' strings, got {item!r}",
        )
        env = environments.get(item["env"])
        _require(env is not None, f"chaos target env '{item['env']}' is not configured")
        _require(
            not env.is_prod,
            f"chaos target {item['service']} is in production env '{env.name}': refused",
        )
        _require(
            isinstance(item["service"], str) and item["service"],
            "chaos target service must be a non-empty string",
        )
        targets.append(ChaosTarget(env.name, item["service"]))

    blast = _section(raw, "blast_radius", {})
    _require(isinstance(blast, dict), "blast_radius must be a mapping")
    extra = set(blast) - {"max_services_per_incident", "max_actions_per_hour"}
    _require(not extra, f"blast_radius: unknown key(s) {sorted(extra)}")
    limits = BlastRadiusLimits(
        max_services_per_incident=_int_in_range(
            blast.get("max_services_per_incident", MAX_SERVICES_PER_INCIDENT[0]),
            "max_services_per_incident", MAX_SERVICES_PER_INCIDENT,
        ),
        max_actions_per_hour=_int_in_range(
            blast.get("max_actions_per_hour", MAX_ACTIONS_PER_HOUR[0]),
            "max_actions_per_hour", MAX_ACTIONS_PER_HOUR,
        ),
    )

    rules_path = DEFAULT_RULES_FILE
    if "policy_rules" in raw:
        _require(isinstance(raw["policy_rules"], str), "policy_rules must be a path string")
        rules_path = base / raw["policy_rules"]

    data_dir = Path(DEFAULT_DATA_DIR)
    if "data_dir" in raw:
        _require(isinstance(raw["data_dir"], str), "data_dir must be a path string")
        data_dir = base / raw["data_dir"]
    if os.getenv("CHAOS_PILOT_DATA_DIR"):
        data_dir = Path(os.environ["CHAOS_PILOT_DATA_DIR"])

    dry_run = raw.get("dry_run", False)
    _require(isinstance(dry_run, bool), "dry_run must be true or false")
    env_dry_run = _env_flag("CHAOS_PILOT_DRY_RUN")
    if env_dry_run is not None:
        dry_run = env_dry_run

    return ChaosPilotConfig(
        environments=environments,
        chaos_targets=tuple(targets),
        blast_radius=limits,
        policy_rules=rules_path,
        data_dir=data_dir,
        dry_run=dry_run,
        agent=_agent_settings(raw),
        verify=_verify_settings(raw),
        source=source,
    )


@dataclass(frozen=True)
class V2Safety:
    """The v2 safety components, built and validated at startup when CHAOS_PILOT_V2=true."""
    config: ChaosPilotConfig
    policy: object  # chaos_pilot.policy.v2.PolicyEngine
    history: object  # chaos_pilot.policy.v2.ActionHistory
    audit: object  # chaos_pilot.audit.log.AuditLog


def build_v2_safety(kill_switch, config_path: str | Path | None = None) -> V2Safety:
    """Load config + rules and build the v2 policy and audit log. Raises on bad config."""
    # Imported here so the v1 app never imports v2 modules while the flag is off.
    from chaos_pilot.audit.log import AuditLog
    from chaos_pilot.policy.v2 import ActionHistory, PolicyEngine, load_rules

    config = load_config(config_path)
    rules = load_rules(config.policy_rules, config)
    history = ActionHistory()
    policy = PolicyEngine(rules, config, kill_switch=kill_switch, history=history)
    return V2Safety(config, policy, history, AuditLog(config.audit_log_path))
