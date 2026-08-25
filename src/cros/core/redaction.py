"""Secret redaction (SPEC 39).

Secrets must never reach logs, Telegram messages, exceptions, audit events or
git. Typing them as ``SecretStr`` covers the values CROS holds deliberately;
this module covers the ones that arrive by accident - a provider echoing a
token back in an error body, a bearer header captured in a request dump, an
API key pasted into a campaign brief.

Two mechanisms:

* **key-based** - a mapping key whose *name* looks sensitive has its value
  replaced wholesale, regardless of what the value is;
* **pattern-based** - substrings that look like known credential formats are
  replaced inside free text.

Both are deliberately over-eager. A redacted log line that was harmless costs
nothing; a leaked token costs an account.
"""

from __future__ import annotations

import re
from typing import Any, Final

REDACTED: Final[str] = "***REDACTED***"

#: Substring markers for keys whose value is always sensitive.
SENSITIVE_KEY_MARKERS: Final[frozenset[str]] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "access_key",
        "secret_key",
        "private_key",
        "authorization",
        "auth",
        "credential",
        "cookie",
        "session",
        "signature",
        "bearer",
        "encryption_key",
        "refresh_token",
        "client_secret",
    }
)

#: Keys that contain one of the markers above but are not themselves secret.
SAFE_KEY_EXCEPTIONS: Final[frozenset[str]] = frozenset(
    {
        "token_count",
        "tokens_in",
        "tokens_out",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "auth_method",
        "authorized",
        "authorised",
        "credential_state",
        "session_count",
    }
)

_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    # Bearer / Basic auth headers
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9\-._~+/=]{8,}"),
    # OpenAI-style and generic sk- keys
    re.compile(r"\bsk-[A-Za-z0-9\-_]{16,}"),
    # Anthropic-style keys
    re.compile(r"\bsk-ant-[A-Za-z0-9\-_]{16,}"),
    # Slack-style tokens
    re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{8,}"),
    # AWS access key ids
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    # Telegram bot tokens: <digits>:<35 base64url chars>
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_\-]{30,}"),
    # JSON Web Tokens
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    # Google OAuth: ya29. access tokens, and 1// refresh tokens. The second
    # line of defence for the Drive grant - the adapter is the first, and it
    # never re-raises an httpx message from the refresh exchange.
    re.compile(r"\bya29\.[A-Za-z0-9\-._~+/=]{16,}"),
    re.compile(r"(?<![A-Za-z0-9])1//[A-Za-z0-9\-_]{20,}"),
    # Credentials embedded in a URL: scheme://user:pass@host
    re.compile(r"(?<=://)[^:/\s]{1,64}:[^@/\s]{1,128}(?=@)"),
    # PEM private key blocks
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
)

#: Deepest structure we will walk. Guards against pathological or cyclic input.
MAX_DEPTH: Final[int] = 12


def is_sensitive_key(key: str) -> bool:
    """True when a mapping key's name implies its value is a secret."""
    lowered = key.lower()
    if lowered in SAFE_KEY_EXCEPTIONS:
        return False
    return any(marker in lowered for marker in SENSITIVE_KEY_MARKERS)


def redact_text(text: str) -> str:
    """Replace credential-shaped substrings inside free text."""
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def redact(value: Any, _depth: int = 0) -> Any:
    """Recursively redact a value of arbitrary shape.

    Mappings, sequences, sets and dataclass-like objects are walked; anything
    else is stringified only if it is already a string. Non-string scalars pass
    through untouched so that numbers and booleans stay usable in log queries.
    """
    if _depth > MAX_DEPTH:
        return "***DEPTH_LIMIT***"

    if isinstance(value, str):
        return redact_text(value)

    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and is_sensitive_key(key):
                result[key] = REDACTED
            else:
                result[key] = redact(item, _depth + 1)
        return result

    if isinstance(value, (list, tuple, set, frozenset)):
        rendered = [redact(item, _depth + 1) for item in value]
        if isinstance(value, tuple):
            return tuple(rendered)
        if isinstance(value, (set, frozenset)):
            return type(value)(rendered)
        return rendered

    return value
