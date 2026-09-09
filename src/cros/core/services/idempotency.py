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
from urllib.parse import parse_qsl, urlencode, urlsplit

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


#: Query parameters that identify who sent the visitor, never which campaign is
#: being looked at. Two links to one campaign differing only in these are one
#: campaign, and treating them as two is what makes CROS pay to parse it twice.
_TRACKING_PARAMS: Final[frozenset[str]] = frozenset(
    {
        "ref",
        "referrer",
        "referral",
        "fbclid",
        "gclid",
        "igshid",
        "mc_cid",
        "mc_eid",
        "source",
        "src",
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "utm_id",
    }
)


def canonical_url(url: str | None) -> str | None:
    """The identity of a campaign's page, with the noise taken off.

    **The defect this exists for.** Deduplication hashed the brief's *text*, so
    the same campaign arriving twice by two routes - a link the operator pasted
    and the same page read by the listing sweep - produced two different hashes,
    two campaigns and two paid LLM parses. On 2026-09-08 that cost 1.80 USD in
    an hour, and it scales with how well the rest of the system works: the more
    ways in there are, the more often one campaign comes through two of them.

    Text and URL answer different questions and both are needed. The text hash
    catches the same brief pasted twice with no link at all; this catches the
    same *page* however its text was extracted, which is the case the text hash
    structurally cannot see, because two extractions of one page are never
    byte-identical.

    Deliberately conservative. The scheme, host and path decide identity, the
    fragment never does, and a query parameter is dropped only when it is a
    known tracking tag - because a campaign id routinely lives in a query
    parameter, and dropping those would merge two real campaigns into one.
    That is the failure worth avoiding: paying twice is money, merging is a
    campaign silently abandoned against a stranger.

    ``None`` in, ``None`` out, and the same for anything with no host - a
    campaign with no URL is normal and is not a campaign matching every other
    campaign that also has none.
    """
    if not url or not url.strip():
        return None

    parsed = urlsplit(url.strip())
    host = parsed.hostname
    if not host or not parsed.scheme:
        return None

    host = host.removeprefix("www.")
    if parsed.port and parsed.port not in (80, 443):
        host = f"{host}:{parsed.port}"

    # A trailing slash is a typing accident, not a different page.
    path = parsed.path.rstrip("/") or "/"

    kept = sorted(
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if key.lower() not in _TRACKING_PARAMS
    )
    query = urlencode(kept)

    # The scheme is normalised away: http and https serve one page, and a
    # campaign linked over each is not two campaigns.
    return f"{host}{path}?{query}" if query else f"{host}{path}"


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
