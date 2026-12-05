import time

import pytest

from chaos_pilot.evidence.redact import (
    API_TOKEN,
    AWS_ACCESS_KEY_ID,
    AWS_SECRET_KEY,
    AWS_SESSION_TOKEN,
    BEARER_TOKEN,
    CARD_NUMBER,
    CONNECTION_STRING,
    EMAIL,
    JWT,
    PASSWORD,
    redact,
    redact_value,
)

AWS_KEY_ID = "AKIAIOSFODNN7EXAMPLE"
AWS_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
SESSION = "IQoJb3JpZ2luX2VjEJr//////////wEaCXVzLWVhc3QtMSJHMEUCIQDexampletoken0123456789"
JWT_TOKEN = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)


def assert_gone(text: str, *secrets: str):
    for secret in secrets:
        assert secret not in text, f"{secret!r} survived redaction: {text!r}"


@pytest.mark.parametrize(
    "line, secret, kind",
    [
        (f"using key {AWS_KEY_ID} for upload", AWS_KEY_ID, AWS_ACCESS_KEY_ID),
        ("temp creds ASIAY34FZKBOKMUTVV7A issued", "ASIAY34FZKBOKMUTVV7A", AWS_ACCESS_KEY_ID),
        (f"aws_secret_access_key={AWS_SECRET}", AWS_SECRET, AWS_SECRET_KEY),
        (f'{{"SecretAccessKey": "{AWS_SECRET}"}}', AWS_SECRET, AWS_SECRET_KEY),
        (f"AWS_SESSION_TOKEN={SESSION}", SESSION, AWS_SESSION_TOKEN),
        (f"token blob {SESSION} end", SESSION, AWS_SESSION_TOKEN),
        ("Authorization: Bearer abc123DEF456ghi789.xyz", "abc123DEF456ghi789.xyz", BEARER_TOKEN),
        (f"auth header {JWT_TOKEN}", JWT_TOKEN, JWT),
        ("ANTHROPIC key sk-ant-api03-AbCdEfGhIjKlMnOp", "sk-ant-api03-AbCdEfGhIjKlMnOp", API_TOKEN),
        ("gh token ghp_aBcDeFgHiJkLmNoPqRsTuVwXyZ012345", "ghp_aBcDeFgHiJkLmNoPqRsTuVwXyZ012345", API_TOKEN),
        ("db password=hunter2 retrying", "hunter2", PASSWORD),
        ("PASSWD: s3cr3t!x", "s3cr3t!x", PASSWORD),
        ('{"user": "app", "password": "Pa55word!"}', "Pa55word!", PASSWORD),
        ("api_key=abcd1234efgh&page=2", "abcd1234efgh", PASSWORD),
        ("Server=db;User Id=app;Password=Tr0ub4dor;", "Tr0ub4dor", PASSWORD),
        ("DATABASE_URL=postgres://app:Sup3rS3cret@db.internal:5432/shop", "app:Sup3rS3cret",
         CONNECTION_STRING),
        ("redis://default:r3dispw@cache:6379/0", "default:r3dispw", CONNECTION_STRING),
        ("order placed by jane.doe+shop@example.co.uk", "jane.doe+shop@example.co.uk", EMAIL),
        ("card 4111 1111 1111 1111 declined", "4111 1111 1111 1111", CARD_NUMBER),
        ("card 4111-1111-1111-1111 declined", "4111-1111-1111-1111", CARD_NUMBER),
        ("mc=5555555555554444", "5555555555554444", CARD_NUMBER),
        ("amex 378282246310005 ok", "378282246310005", CARD_NUMBER),
        ("discover 6011111111111117.", "6011111111111117", CARD_NUMBER),
    ],
)
def test_planted_secrets_are_fully_redacted_and_counted(line, secret, kind):
    result = redact(line)
    assert_gone(result.text, secret)
    assert f"[REDACTED:{kind}]" in result.text
    assert result.counts.get(kind, 0) >= 1


def test_counts_per_type_in_a_mixed_log():
    log = "\n".join([
        f"boot: AWS_ACCESS_KEY_ID={AWS_KEY_ID}",
        f"boot: aws_secret_access_key={AWS_SECRET}",
        "checkout user=bob@example.com password=letmein card=4111111111111111",
        "refund for alice@example.com card 5555 5555 5555 4444",
        "conn postgres://svc:pw1234@db:5432/orders",
    ])
    result = redact(log)
    assert result.counts == {
        AWS_ACCESS_KEY_ID: 1,
        AWS_SECRET_KEY: 1,
        EMAIL: 2,
        PASSWORD: 1,
        CARD_NUMBER: 2,
        CONNECTION_STRING: 1,
    }
    assert result.total == 8
    assert_gone(
        result.text, AWS_KEY_ID, AWS_SECRET, "bob@example.com", "alice@example.com",
        "letmein", "4111111111111111", "5555 5555 5555 4444", "svc:pw1234",
    )
    # Context useful for diagnosis survives.
    assert "postgres://[REDACTED:connection_string]@db:5432/orders" in result.text


NORMAL_LINES = [
    '2026-12-05T09:42:13.512Z INFO GET /api/products 200 12ms request_id=7f9c2b1e-3a4d-4c8e-9f21-0b6d5e8a1c3f',
    "10.0.1.23 - - [05/Dec/2026:09:42:13 +0000] \"POST /checkout HTTP/1.1\" 502 0 \"-\" \"k6/0.52\"",
    "ts=1733400000000 level=warn msg=\"slow downstream\" latency_ms=1834 upstream=payments-api:8080",
    "service chaos-pilot-service has reached a steady state.",
    "arn:aws:ecs:eu-west-1:123456789012:task/chaos-pilot-cluster/0f1e2d3c4b5a69788796a5b4c3d2e1f0",
    "(service payments-api) has started 2 tasks: (task 9a8b7c6d5e4f3a2b1c0d).",
    "Task stopped: Essential container in task exited (exit code 137, OOMKilled)",
    "Target.FailedHealthChecks on 10.0.2.15:8080 for target group tg-shop/abc123def456",
    "build sha 3f2a9c1b8e7d6f5a4b3c2d1e0f9a8b7c6d5e4f3a version v1.4.2",
    "order 4111111111111112 not found",           # Luhn-invalid 16 digits
    "epoch_ms=1733400123456 next=1733400183456",  # 13-digit timestamps
    "phone +44 20 7946 0958 ext 1234",
    "DeprecationWarning: pkg_resources is deprecated as an API",
    "token bucket refilled: 40 tokens available",
    "tests pass: 12 failed: 0",
]


@pytest.mark.parametrize("line", NORMAL_LINES)
def test_normal_log_lines_are_unchanged(line):
    result = redact(line)
    assert result.text == line
    assert result.counts == {}


def test_redact_is_idempotent_and_pure():
    text = f"key={AWS_KEY_ID} pw: password=abc123 mail x@y.io"
    first = redact(text)
    assert redact(text) == first             # same input, same output
    again = redact(first.text)
    assert again.text == first.text          # already-redacted text is stable
    assert again.counts == {}                # and not counted twice
    assert text == f"key={AWS_KEY_ID} pw: password=abc123 mail x@y.io"


def test_empty_input():
    assert redact("").text == ""
    assert redact("").counts == {}


def test_redact_value_walks_structures_and_does_not_mutate_input():
    payload = {
        "service": "payments-api",
        "env": ["DATABASE_URL=postgres://u:p4ss@db/x", "LOG_LEVEL=info"],
        "nested": {"password": "plainvalue", "note": f"key {AWS_KEY_ID}"},
        "count": 3,
    }
    original = {**payload, "env": list(payload["env"]), "nested": dict(payload["nested"])}
    clean, counts = redact_value(payload)
    assert payload == original
    assert clean["service"] == "payments-api"
    assert clean["count"] == 3
    assert clean["env"][1] == "LOG_LEVEL=info"
    assert "p4ss" not in clean["env"][0]
    assert clean["nested"]["password"] == "[REDACTED:password]"
    assert AWS_KEY_ID not in clean["nested"]["note"]
    assert counts == {CONNECTION_STRING: 1, PASSWORD: 1, AWS_ACCESS_KEY_ID: 1}


def test_redacting_1mb_of_logs_is_fast():
    chunk = "\n".join(NORMAL_LINES + [f"leak password=abc{AWS_KEY_ID}"]) + "\n"
    text = chunk * (1_000_000 // len(chunk) + 1)
    start = time.perf_counter()
    result = redact(text)
    elapsed = time.perf_counter() - start
    assert AWS_KEY_ID not in result.text
    assert elapsed < 2.0, f"redact took {elapsed:.2f}s for {len(text)} chars"
