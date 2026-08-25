"""Secret redaction tests (SPEC 35: security tests, SPEC 39).

A leaked token costs an account. An over-redacted log line costs nothing. These
tests encode that asymmetry: they check that redaction is aggressive, and that
it never mangles the numeric fields operators actually query on.
"""

from __future__ import annotations

import pytest

from cros.core.redaction import REDACTED, is_sensitive_key, redact, redact_text

pytestmark = [pytest.mark.security, pytest.mark.unit]


# --- key-based --------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "password",
        "api_key",
        "apiKey",
        "TELEGRAM_BOT_TOKEN",
        "access_key",
        "secret_key",
        "authorization",
        "refresh_token",
        "client_secret",
        "credential_payload",
        "encryption_key",
        "cookie",
        "signature",
    ],
)
def test_sensitive_keys_are_redacted(key: str) -> None:
    assert is_sensitive_key(key)
    assert redact({key: "super-secret-value"})[key] == REDACTED


@pytest.mark.parametrize(
    "key",
    ["token_count", "input_tokens", "output_tokens", "auth_method", "session_count"],
)
def test_safe_lookalike_keys_survive(key: str) -> None:
    """Cost and telemetry fields contain 'token' but are not secrets.

    Redacting them would make every LLM cost record unusable.
    """
    assert not is_sensitive_key(key)
    assert redact({key: 1234})[key] == 1234


def test_non_string_values_pass_through() -> None:
    """Numbers and booleans stay queryable."""
    payload = {"views": 12345, "ok": True, "ratio": None}
    assert redact(payload) == payload


# --- pattern-based ----------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Bearer abcdefghijklmnopqrstuvwxyz012345",
        "sk-abcdefghijklmnopqrstuvwxyz0123456789",
        "sk-ant-abcdefghijklmnopqrstuvwxyz012345",
        "xoxb-123456789012-abcdefghijklmnop",
        "AKIAIOSFODNN7EXAMPLE",
        "123456789:AAHqwertyuiopasdfghjklzxcvbnm1234567",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.abcdefghijklmnop",
        "ya29.a0AfB_byGabcdefghijklmnopqrstuvwxyz0123456789",
        "1//0gabcdefghijklmnopqrstuvwxyz0123456789",
    ],
)
def test_credential_shaped_strings_are_redacted(text: str) -> None:
    assert REDACTED in redact_text(f"call failed with {text} in the response")


def test_credentials_in_urls_are_redacted() -> None:
    """A database URL in an exception is the classic accidental leak."""
    url = "postgresql://cros:hunter2@db.internal:5432/cros"
    assert "hunter2" not in redact_text(url)


def test_private_key_blocks_are_redacted() -> None:
    pem = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEAxyz\nabc123\n"
        "-----END RSA PRIVATE KEY-----"
    )
    assert "MIIEowIBAAKCAQEAxyz" not in redact_text(pem)


def test_ordinary_text_is_untouched() -> None:
    message = "Campaign 42 scored an EV of 72 USD over 42 minutes"
    assert redact_text(message) == message


# --- structure walking ------------------------------------------------------


def test_nested_structures_are_walked() -> None:
    payload = {
        "input": {"provider": "openai", "config": {"api_key": "sk-live-abcdefghijklmnop"}},
        "output": [{"token": "xoxb-secret-value"}, {"views": 10}],
    }
    result = redact(payload)
    assert result["input"]["config"]["api_key"] == REDACTED
    assert result["output"][0]["token"] == REDACTED
    assert result["output"][1]["views"] == 10


def test_tuples_and_sets_keep_their_type() -> None:
    assert isinstance(redact(("a", "b")), tuple)
    assert isinstance(redact({"a", "b"}), set)


def test_depth_limit_stops_runaway_structures() -> None:
    """Guards against pathological nesting rather than trusting input shape."""
    payload: dict[str, object] = {"level": "bottom"}
    for _ in range(30):
        payload = {"nested": payload}
    rendered = str(redact(payload))
    assert "DEPTH_LIMIT" in rendered


def test_audit_payload_with_secret_is_scrubbed() -> None:
    """The realistic case: a provider echoes the key back in an error body."""
    event_payload = {
        "input": {"campaign_id": "abc-123"},
        "decision": {"verdict": "REJECT"},
        "output": {
            "provider_error": "401 Unauthorized for key sk-live-abcdefghijklmnopqrs",
            "authorization": "Bearer abcdefghijklmnopqrstuvwx",
        },
    }
    result = redact(event_payload)
    assert result["output"]["authorization"] == REDACTED
    assert "sk-live-abcdefghijklmnopqrs" not in result["output"]["provider_error"]
    assert result["decision"]["verdict"] == "REJECT"
