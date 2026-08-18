"""Idempotency key derivation (SPEC 15).

The rule CROS follows: **an idempotency key is derived from business identity,
never generated randomly.** A random key protects against nothing, because a
retry generates a different one. A derived key means the retry computes the
same value, collides with the unique constraint already in the database, and
returns the existing outcome instead of creating a second post, submission or
payout.

Keys are stable across process restarts, worker replacements and code
redeploys, so they must never incorporate a PID, a timestamp, a UUID4 or
anything else that varies between attempts at the same logical operation.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Final

#: Bumped only if the derivation scheme itself changes. Bumping it invalidates
#: every existing key, so it is a deliberate, breaking act.
KEY_SCHEME_VERSION: Final[str] = "v1"

_FORBIDDEN_COMPONENT_TYPES: Final[tuple[type, ...]] = (float,)


def derive_key(operation: str, **components: Any) -> str:
    """Derive a deterministic idempotency key.

    Args:
        operation: logical operation name, e.g. ``"publish_post"``.
        components: the business identity of the operation. Order does not
            matter; the components are sorted before hashing.

    Floats are rejected: their repr is platform-sensitive, which would let the
    same operation hash differently on two machines.
    """
    if not operation or not operation.strip():
        raise ValueError("operation must be a non-empty string")
    if not components:
        raise ValueError(f"operation {operation!r} requires at least one identity component")

    normalised: dict[str, str] = {}
    for name in sorted(components):
        value = components[name]
        if value is None:
            raise ValueError(
                f"Idempotency component {name!r} is None; an unknown identity "
                "cannot produce a stable key"
            )
        if isinstance(value, _FORBIDDEN_COMPONENT_TYPES):
            raise ValueError(f"Idempotency component {name!r} must not be a float")
        normalised[name] = str(value)

    payload = json.dumps(
        {"scheme": KEY_SCHEME_VERSION, "op": operation, "components": normalised},
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"{operation}:{digest[:48]}"


def content_hash(text: str) -> str:
    """SHA-256 of a brief or asset, used for deduplication (V7 correction #8).

    Whitespace is normalised first so that a brief reposted with different line
    wrapping is recognised as the same brief and does not trigger a second paid
    parse.
    """
    normalised = " ".join(text.split())
    return hashlib.sha256(normalised.encode("utf-8")).hexdigest()


# --- Canonical keys for the operations that must never happen twice ---------


def publish_key(clip_id: Any, account_id: Any, platform: str) -> str:
    """One clip, one account, one platform - at most one live post."""
    return derive_key("publish_post", clip=clip_id, account=account_id, platform=platform)


def submission_key(campaign_id: Any, post_id: Any) -> str:
    return derive_key("submit_post", campaign=campaign_id, post=post_id)


def expected_payout_key(submission_id: Any) -> str:
    """An *expectation* is identified by what it is owed for.

    Deliberately not :func:`payout_key`: at the moment CROS works out that a
    campaign owes something, no payer reference exists yet, and a key derived
    from a reference that arrives later would let the same expectation be
    written twice - once before the money and once after. One accepted
    submission, one expectation, whatever order the facts turn up in.
    """
    return derive_key("expect_payout", submission=submission_id)


def payout_key(source: str, external_id: str) -> str:
    """Payouts are identified by the payer's own reference.

    Re-importing the same statement must not double-count revenue.
    """
    return derive_key("record_payout", source=source, external_id=external_id)


def cost_key(provider: str, provider_request_id: str) -> str:
    """A provider request id identifies a spend exactly once."""
    return derive_key("record_cost", provider=provider, request=provider_request_id)
