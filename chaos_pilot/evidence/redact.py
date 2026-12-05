"""Redact secrets and PII from text before it reaches an LLM, the audit log or a report.

redact() is pure: patterns are compiled once at import, there is no I/O and no state.
Each match becomes "[REDACTED:<type>]" and is counted per type. Passes run in a fixed
order, most specific first, and never re-match text that is already redacted.

Precision over recall where a broad pattern would damage normal log lines: AWS secret keys
and session tokens are redacted only next to a keyword (a bare 40-character string is too
common), and card numbers need a card prefix, a valid length and a Luhn check (so epoch-ms
timestamps and request IDs survive).
"""
import re
from dataclasses import dataclass, field
from typing import Any

REDACTED = "[REDACTED:{}]"

# Type names (keys of RedactionResult.counts).
CONNECTION_STRING = "connection_string"
JWT = "jwt"
BEARER_TOKEN = "bearer_token"
API_TOKEN = "api_token"
AWS_ACCESS_KEY_ID = "aws_access_key_id"
AWS_SESSION_TOKEN = "aws_session_token"
AWS_SECRET_KEY = "aws_secret_key"
PASSWORD = "password"
EMAIL = "email"
CARD_NUMBER = "card_number"


@dataclass(frozen=True)
class RedactionResult:
    text: str
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.counts.values())


# scheme://user:password@host -> scheme://[REDACTED:connection_string]@host
_CONNECTION = re.compile(
    r"(?P<keep>\b[a-zA-Z][a-zA-Z0-9+.\-]{1,20}://)(?P<secret>[^\s/:@\[\]]+:[^\s/@]+)(?=@)"
)
_JWT = re.compile(r"\beyJ[A-Za-z0-9_\-]{5,}\.eyJ[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}")
_BEARER = re.compile(r"(?P<keep>\b[Bb]earer\s+)(?P<secret>[A-Za-z0-9\-._~+/]{8,}=*)")
_API_TOKEN = re.compile(
    r"\b(?:sk-ant-[A-Za-z0-9_\-]{10,}"
    r"|sk-[A-Za-z0-9]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|xox[abprs]-[A-Za-z0-9\-]{10,}"
    r"|AIza[A-Za-z0-9_\-]{35})"
)
_AWS_KEY_ID = re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA|AGPA|AIDA|AROA|ANPA|ANVA|AIPA)[A-Z0-9]{16}\b")

# key <sep> value, where sep is =, :, or a JSON "key": "value". Value optionally quoted.
_KV_TEMPLATE = (
    r"(?P<keep>(?P<q1>[\"']?)\b(?:{keys})(?P=q1)\s*(?:=|:)\s*(?P<q2>[\"']?))"
    r"(?P<secret>{value})"
)
_SESSION_KV = re.compile(
    _KV_TEMPLATE.format(
        keys=r"aws_session_token|aws_security_token|sessiontoken|session_token"
        r"|x-amz-security-token",
        value=r"[A-Za-z0-9/+=]{16,}",
    ),
    re.IGNORECASE,
)
# STS session tokens have recognisable prefixes even without a keyword.
_SESSION_BARE = re.compile(r"\b(?:IQoJb3JpZ2lu|FwoGZXIvYXdz)[A-Za-z0-9/+=]{20,}")
_SECRET_KV = re.compile(
    _KV_TEMPLATE.format(
        keys=r"aws_secret_access_key|secret_access_key|secretaccesskey|aws_secret_key",
        value=r"[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])",
    ),
    re.IGNORECASE,
)
_PASSWORD_KV = re.compile(
    _KV_TEMPLATE.format(
        keys=r"password|passwd|pwd|secret|client_secret|api[_-]?key|apikey"
        r"|access[_-]?token|auth[_-]?token|refresh[_-]?token|token|private[_-]?key",
        # Unquoted: up to whitespace, comma, semicolon, & or a closing bracket/quote.
        value=r"(?!\[REDACTED:)[^\s\"',;&}\]]+",
    ),
    re.IGNORECASE,
)
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
# 13-19 digits, optional single space or dash between digits, not inside a longer number.
_CARD_CANDIDATE = re.compile(r"(?<![\w\-.])\d(?:[ \-]?\d){12,18}(?!\w)(?!-\d)")


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = ord(ch) - 48
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _card_brand_ok(digits: str) -> bool:
    """Known card prefix and a length that brand uses. Rejects most timestamps and IDs."""
    n = len(digits)
    if digits[0] == "4":
        return n in (13, 16, 19)  # Visa
    two, four = int(digits[:2]), int(digits[:4])
    if 51 <= two <= 55 or 2221 <= four <= 2720:
        return n == 16  # Mastercard
    if two in (34, 37):
        return n == 15  # Amex
    if digits.startswith("6011") or two == 65 or 644 <= int(digits[:3]) <= 649:
        return 16 <= n <= 19  # Discover
    if 3528 <= four <= 3589:
        return 16 <= n <= 19  # JCB
    if two in (36, 38, 39) or 300 <= int(digits[:3]) <= 305:
        return 14 <= n <= 19  # Diners
    return False


def _is_card(candidate: str) -> bool:
    digits = candidate.replace(" ", "").replace("-", "")
    return 13 <= len(digits) <= 19 and _card_brand_ok(digits) and _luhn_ok(digits)


def redact(text: str) -> RedactionResult:
    """Return the redacted text and how many items of each type were replaced."""
    if not text:
        return RedactionResult(text or "", {})
    counts: dict[str, int] = {}

    def whole(kind):
        def repl(_m):
            counts[kind] = counts.get(kind, 0) + 1
            return REDACTED.format(kind)
        return repl

    def keep_prefix(kind):
        def repl(m):
            counts[kind] = counts.get(kind, 0) + 1
            return m.group("keep") + REDACTED.format(kind)
        return repl

    def card(m):
        if not _is_card(m.group(0)):
            return m.group(0)
        counts[CARD_NUMBER] = counts.get(CARD_NUMBER, 0) + 1
        return REDACTED.format(CARD_NUMBER)

    out = _CONNECTION.sub(keep_prefix(CONNECTION_STRING), text)
    out = _JWT.sub(whole(JWT), out)
    out = _BEARER.sub(keep_prefix(BEARER_TOKEN), out)
    out = _API_TOKEN.sub(whole(API_TOKEN), out)
    out = _AWS_KEY_ID.sub(whole(AWS_ACCESS_KEY_ID), out)
    out = _SESSION_KV.sub(keep_prefix(AWS_SESSION_TOKEN), out)
    out = _SESSION_BARE.sub(whole(AWS_SESSION_TOKEN), out)
    out = _SECRET_KV.sub(keep_prefix(AWS_SECRET_KEY), out)
    out = _PASSWORD_KV.sub(keep_prefix(PASSWORD), out)
    out = _EMAIL.sub(whole(EMAIL), out)
    out = _CARD_CANDIDATE.sub(card, out)
    return RedactionResult(out, counts)


def redact_value(value: Any) -> tuple[Any, dict[str, int]]:
    """Redact every string inside nested dicts/lists/tuples. Returns a new structure.

    A dict value whose key itself names a secret (e.g. {"password": "x"}) is redacted whole,
    because the value alone carries no keyword for redact() to anchor on.
    """
    counts: dict[str, int] = {}

    def add(more):
        for k, v in more.items():
            counts[k] = counts.get(k, 0) + v

    def walk(v, key=None):
        if isinstance(v, str):
            if key is not None and _SECRET_KEY_NAME.fullmatch(key) and v:
                add({PASSWORD: 1})
                return REDACTED.format(PASSWORD)
            result = redact(v)
            add(result.counts)
            return result.text
        if isinstance(v, dict):
            return {k: walk(item, k if isinstance(k, str) else None) for k, item in v.items()}
        if isinstance(v, (list, tuple)):
            return type(v)(walk(item) for item in v)
        return v

    return walk(value), counts


_SECRET_KEY_NAME = re.compile(
    r"(?i)(?:password|passwd|pwd|secret|client_secret|api[_-]?key|apikey|access[_-]?token"
    r"|auth[_-]?token|refresh[_-]?token|token|private[_-]?key|aws_secret_access_key"
    r"|aws_session_token|secret_access_key|session_token)"
)
