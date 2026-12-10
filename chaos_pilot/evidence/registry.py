"""Evidence tool registry and the one entry point that runs a tool: run_tool().

@evidence_tool registers a function with its name, description, parameter schema and
output bounds. The registry hands M4 the tools as Claude tool-use definitions
({name, description, input_schema}).

run_tool(name, args, scope, aws=..., audit=...) never raises. In order, it:
  1. validates args (unknown/missing/wrong type -> InvalidArgument error result),
  2. clamps integers to their bounds and says so in `notes`,
  3. runs the tool; AWS failures and tool errors become {error: {code, message, hint}},
  4. normalises the result to plain JSON,
  5. REDACTS the whole result (secrets and PII, evidence/redact.py),
  6. only then truncates (strings to max_field_chars, items to max_items, the whole result
     to max_chars) with `truncated: true`. Redacting first means a cut can never split a
     secret so that the redaction pattern misses the half that remains,
  7. writes one TOOL_CALL audit event (tool, args, item count, truncated, duration, error).

Every result is data, marked untrusted: true; M4 wraps it as such in the prompt.
"""
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from chaos_pilot.audit.log import EventType
from chaos_pilot.evidence.client import AwsCallFailed, NotReadOnly
from chaos_pilot.evidence.errors import EvidenceError
from chaos_pilot.evidence.redact import redact_value

logger = logging.getLogger(__name__)

TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
AUDIT_ACTOR = "evidence"
DEFAULT_MAX_FIELD_CHARS = 1000
CUT_MARK = "…[cut]"

ACCESS_DENIED = {"AccessDenied", "AccessDeniedException", "UnauthorizedOperation",
                 "UnauthorizedException", "NotAuthorized", "AuthorizationError"}
THROTTLED = {"Throttling", "ThrottlingException", "TooManyRequestsException",
             "RequestLimitExceeded", "RateExceeded", "ProvisionedThroughputExceededException"}
NOT_FOUND = {"ClusterNotFoundException", "ServiceNotFoundException", "ResourceNotFoundException",
             "TargetGroupNotFound", "LoadBalancerNotFound", "ListenerNotFound",
             "InvalidGroup.NotFound", "InvalidGroupId.Malformed"}


@dataclass
class Output:
    """What a tool function returns: a list (items) and/or an object (data), plus notes."""
    items: list | None = None
    data: dict | None = None
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    params: dict[str, dict]
    required: tuple[str, ...]
    max_items: int
    max_chars: int
    max_field_chars: int
    fn: Callable[..., Output]

    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {k: dict(v) for k, v in self.params.items()},
            "required": list(self.required),
            "additionalProperties": False,
        }

    def definition(self) -> dict:
        """Claude tool-use definition."""
        return {"name": self.name, "description": self.description,
                "input_schema": self.input_schema()}


class EvidenceRegistry:
    def __init__(self):
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if not TOOL_NAME.match(spec.name):
            raise ValueError(f"invalid tool name {spec.name!r}")
        if spec.name in self._tools:
            raise ValueError(f"duplicate evidence tool {spec.name!r}")
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def specs(self) -> list[ToolSpec]:
        return [self._tools[n] for n in self.names()]

    def tool_definitions(self) -> list[dict]:
        return [spec.definition() for spec in self.specs()]


REGISTRY = EvidenceRegistry()


def evidence_tool(
    name: str,
    description: str,
    params: dict[str, dict] | None = None,
    *,
    required: tuple[str, ...] = (),
    max_items: int = 50,
    max_chars: int = 20_000,
    max_field_chars: int = DEFAULT_MAX_FIELD_CHARS,
    registry: EvidenceRegistry | None = None,
):
    """Register fn(aws, scope, **args) -> Output as an evidence tool."""
    def decorate(fn):
        (registry or REGISTRY).register(ToolSpec(
            name=name, description=description, params=dict(params or {}),
            required=tuple(required), max_items=max_items, max_chars=max_chars,
            max_field_chars=max_field_chars, fn=fn,
        ))
        return fn
    return decorate


# ---- arguments -------------------------------------------------------------------------------

def _validate(spec: ToolSpec, args) -> tuple[dict, list[str]]:
    """Returns (clean args with defaults, clamp notes). Raises EvidenceError on bad input."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise EvidenceError("InvalidArgument", "Arguments must be an object")
    unknown = sorted(set(args) - set(spec.params))
    if unknown:
        raise EvidenceError("InvalidArgument", f"Unknown argument(s): {', '.join(unknown)}",
                            f"{spec.name} takes: {', '.join(spec.params) or 'no arguments'}")
    clean, notes = {}, []
    for key, schema in spec.params.items():
        value = args.get(key)
        if value is None:
            if key in spec.required:
                raise EvidenceError("InvalidArgument", f"Missing required argument '{key}'")
            if "default" in schema:
                clean[key] = schema["default"]
            continue
        kind = schema.get("type")
        if kind == "string":
            if not isinstance(value, str) or not value.strip():
                raise EvidenceError("InvalidArgument", f"'{key}' must be a non-empty string")
            if "enum" in schema and value not in schema["enum"]:
                raise EvidenceError("InvalidArgument", f"'{key}' must be one of: {', '.join(schema['enum'])}")
            if "maxLength" in schema and len(value) > schema["maxLength"]:
                raise EvidenceError("InvalidArgument",
                                    f"'{key}' is longer than {schema['maxLength']} characters")
            clean[key] = value.strip()
        elif kind == "integer":
            if isinstance(value, bool) or not isinstance(value, int):
                raise EvidenceError("InvalidArgument", f"'{key}' must be an integer")
            low, high = schema.get("minimum"), schema.get("maximum")
            clamped = value
            if low is not None and clamped < low:
                clamped = low
            if high is not None and clamped > high:
                clamped = high
            if clamped != value:
                notes.append(f"{key} clamped from {value} to {clamped}")
            clean[key] = clamped
        else:  # pragma: no cover - only string/integer params are declared
            clean[key] = value
    return clean, notes


# ---- errors ----------------------------------------------------------------------------------

def _aws_error(exc: AwsCallFailed) -> dict:
    if exc.code in ACCESS_DENIED:
        return {"code": "AccessDenied", "message": exc.message,
                "hint": f"The read-only role needs {exc.iam_action} "
                        "(see deploy/customer-role/readonly.yaml)."}
    if exc.code in THROTTLED:
        return {"code": "Throttled", "message": exc.message,
                "hint": f"AWS is rate-limiting {exc.iam_action}; try again in a minute, "
                        "with a smaller window or limit."}
    if exc.code in NOT_FOUND:
        return {"code": "NotFound", "message": exc.message,
                "hint": f"{exc.iam_action} found nothing; check the name or the environment."}
    if exc.code == "AwsUnavailable":
        return {"code": "AwsUnavailable", "message": exc.message,
                "hint": "AWS could not be reached (network or timeout); try again later."}
    return {"code": "AwsError", "message": f"{exc.code}: {exc.message}",
            "hint": f"{exc.iam_action} failed."}


# ---- truncation (after redaction) ------------------------------------------------------------

def _size(value) -> int:
    return len(json.dumps(value, sort_keys=True))


def _cap_strings(value, limit: int) -> tuple[Any, int]:
    cut = 0

    def walk(v):
        nonlocal cut
        if isinstance(v, str) and len(v) > limit:
            cut += 1
            return v[: max(limit - len(CUT_MARK), 0)] + CUT_MARK
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return v

    return walk(value), cut


def _fit(result: dict, spec: ToolSpec) -> dict:
    """Bound an (already redacted) result. Sets truncated and explains it in notes."""
    notes = result["notes"]
    for key in ("items", "data"):
        if result.get(key) is not None:
            result[key], cut = _cap_strings(result[key], spec.max_field_chars)
            if cut:
                result["truncated"] = True
                notes.append(f"{cut} long value(s) shortened to {spec.max_field_chars} characters")
    items = result.get("items")
    if items is not None and len(items) > spec.max_items:
        notes.append(f"showing {spec.max_items} of {len(items)} items")
        result["items"] = items[: spec.max_items]
        result["truncated"] = True
    dropped = 0
    while _size(result) > spec.max_chars and result.get("items"):
        result["items"].pop()
        dropped += 1
    if dropped:
        result["truncated"] = True
        notes.append(f"{dropped} more item(s) dropped to stay under {spec.max_chars} characters")
    limit = spec.max_field_chars
    while _size(result) > spec.max_chars and limit > 64:
        limit //= 2
        for key in ("items", "data"):
            if result.get(key) is not None:
                result[key], _ = _cap_strings(result[key], limit)
        result["truncated"] = True
    if _size(result) > spec.max_chars:
        result["data"] = {"omitted": "result too large"} if result.get("data") is not None else None
        result["truncated"] = True
    return result


# ---- run -------------------------------------------------------------------------------------

def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def run_tool(
    name: str,
    args: dict | None,
    scope,
    *,
    aws,
    audit,
    registry: EvidenceRegistry | None = None,
    clock: Callable[[], datetime] = _utc_now,
    timer: Callable[[], float] = time.monotonic,
) -> dict:
    registry = registry or REGISTRY
    started = timer()
    spec = registry.get(name)
    result: dict[str, Any] = {
        "tool": name,
        "scope": scope.describe(),
        "collected_at": clock().isoformat(),
        "untrusted": True,
        "truncated": False,
        "notes": [],
    }
    error: dict | None = None
    output: Output | None = None
    clean_args: dict = {}
    try:
        if spec is None:
            raise EvidenceError("UnknownTool", f"No evidence tool named '{name}'",
                                f"Tools: {', '.join(registry.names())}")
        clean_args, clamp_notes = _validate(spec, args)
        result["notes"].extend(clamp_notes)
        output = spec.fn(aws, scope, **clean_args)
    except EvidenceError as exc:
        error = exc.as_dict()
    except AwsCallFailed as exc:
        error = _aws_error(exc)
    except NotReadOnly as exc:
        error = {"code": "NotAllowed", "message": str(exc),
                 "hint": "Evidence tools may only read."}
    except Exception as exc:  # a tool bug must not end the agent loop
        logger.exception("evidence tool %s failed", name)
        error = {"code": "InternalError", "message": f"{type(exc).__name__} in {name}",
                 "hint": "This is a Chaos-Pilot bug; try another tool."}

    if error is not None:
        result["error"] = error
    elif output is not None:
        if output.items is not None:
            result["items"] = output.items
        if output.data is not None:
            result["data"] = output.data
        result["notes"].extend(output.notes)

    # Plain JSON first, then redact, then (and only then) truncate.
    result = json.loads(json.dumps(result, default=_json_default))
    result, redactions = redact_value(result)
    if spec is not None:
        result = _fit(result, spec)
    elif _size(result) > 20_000:  # pragma: no cover - error results are small
        result["truncated"] = True

    item_count = len(result["items"]) if isinstance(result.get("items"), list) else None
    if audit is not None:
        audit.record(AUDIT_ACTOR, EventType.TOOL_CALL, {
            "tool": name,
            "args": args if isinstance(args, dict) else {"invalid": repr(args)[:200]},
            "env": scope.env,
            "item_count": item_count,
            "truncated": result["truncated"],
            "clamped": [n for n in result["notes"] if " clamped from " in n],
            "redactions": sum(redactions.values()),
            "duration_ms": round((timer() - started) * 1000, 1),
            "error": result.get("error", {}).get("code"),
        })
    return result


def _json_default(value):
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)
