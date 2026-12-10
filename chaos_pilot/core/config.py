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
    source: Path | None = None  # file it was loaded from; None = defaults

    @property
    def audit_log_path(self) -> Path:
        return self.data_dir / "audit.jsonl"


_TOP_KEYS = {"environments", "chaos", "blast_radius", "policy_rules", "data_dir", "dry_run"}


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
