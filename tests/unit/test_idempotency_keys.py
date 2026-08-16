"""Idempotency key derivation tests (SPEC 35: idempotency tests).

The property that matters: the same logical operation always produces the same
key, on any machine, in any process, after any restart. Everything else in
SPEC 15 rests on that.
"""

from __future__ import annotations

import uuid

import pytest

from cros.core.services.idempotency import (
    content_hash,
    cost_key,
    derive_key,
    payout_key,
    publish_key,
    submission_key,
)

pytestmark = pytest.mark.unit


def test_same_inputs_produce_same_key() -> None:
    clip = uuid.UUID("11111111-1111-1111-1111-111111111111")
    account = uuid.UUID("22222222-2222-2222-2222-222222222222")
    assert publish_key(clip, account, "tiktok") == publish_key(clip, account, "tiktok")


def test_component_order_is_irrelevant() -> None:
    """Keyword order in the call must not change the key."""
    assert derive_key("op", a=1, b=2) == derive_key("op", b=2, a=1)


def test_different_components_produce_different_keys() -> None:
    clip = uuid.uuid4()
    account_a, account_b = uuid.uuid4(), uuid.uuid4()
    assert publish_key(clip, account_a, "tiktok") != publish_key(clip, account_b, "tiktok")
    assert publish_key(clip, account_a, "tiktok") != publish_key(clip, account_a, "youtube")


def test_key_is_prefixed_with_operation() -> None:
    """Readable prefix so a key in a log tells you what it belongs to."""
    key = publish_key(uuid.uuid4(), uuid.uuid4(), "tiktok")
    assert key.startswith("publish_post:")


def test_key_fits_the_column() -> None:
    """``idempotency_key`` is VARCHAR(128); a truncated key silently collides."""
    key = publish_key(uuid.uuid4(), uuid.uuid4(), "a-very-long-platform-name-that-goes-on")
    assert len(key) <= 128


def test_none_component_is_rejected() -> None:
    """An unknown identity cannot produce a stable key, so it must not produce one."""
    with pytest.raises(ValueError, match="None"):
        derive_key("op", clip=None)


def test_float_component_is_rejected() -> None:
    """Float repr is platform-sensitive; the same op could hash differently."""
    with pytest.raises(ValueError, match="float"):
        derive_key("op", amount=1.5)


def test_empty_operation_is_rejected() -> None:
    with pytest.raises(ValueError):
        derive_key("", clip="x")


def test_components_are_required() -> None:
    with pytest.raises(ValueError, match="identity component"):
        derive_key("op")


def test_string_and_uuid_components_agree() -> None:
    """A UUID and its string form are the same identity.

    Otherwise a task called with a serialised id from Celery would compute a
    different key than the same task called in-process - and publish twice.
    """
    clip = uuid.uuid4()
    account = uuid.uuid4()
    assert publish_key(clip, account, "tiktok") == publish_key(str(clip), str(account), "tiktok")


# --- content_hash -----------------------------------------------------------


def test_content_hash_normalises_whitespace() -> None:
    """A brief reposted with different wrapping is the same brief.

    Without this, a re-paste would trigger a second paid LLM parse.
    """
    assert content_hash("hello   world") == content_hash("hello world")
    assert content_hash("hello\n\nworld") == content_hash("hello world")
    assert content_hash("  hello world  ") == content_hash("hello world")


def test_content_hash_is_case_sensitive() -> None:
    """Case can carry meaning in a brief (a hashtag, a handle), so it is kept."""
    assert content_hash("Hello") != content_hash("hello")


def test_content_hash_detects_real_changes() -> None:
    assert content_hash("Pay $2 per 1k views") != content_hash("Pay $3 per 1k views")


def test_content_hash_is_sha256_length() -> None:
    assert len(content_hash("anything")) == 64


# --- canonical keys ---------------------------------------------------------


def test_canonical_keys_are_distinct_across_operations() -> None:
    """Two operations sharing components must not share a key."""
    entity_a, entity_b = uuid.uuid4(), uuid.uuid4()
    keys = {
        publish_key(entity_a, entity_b, "tiktok"),
        submission_key(entity_a, entity_b),
        payout_key("source", "ext-1"),
        cost_key("provider", "req-1"),
    }
    assert len(keys) == 4


def test_payout_key_dedups_reimported_statements() -> None:
    """Re-importing the same statement must not double-count revenue."""
    assert payout_key("whop", "txn-8891") == payout_key("whop", "txn-8891")
    assert payout_key("whop", "txn-8891") != payout_key("whop", "txn-8892")
