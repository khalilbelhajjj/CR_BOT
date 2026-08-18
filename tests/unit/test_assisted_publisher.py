"""Assisted publication: what CROS hands a human (SPEC 26, SPEC 6.1).

M6's adapters are blocked on developer access nobody has yet. Assisted mode
never needed it, and the port has always called it "a first-class success case,
not a degraded one" - so these tests hold it to that. A vague package is the
failure mode: "post this somewhere with a good caption" shifts every decision
back onto an operator at 2am, which is the opposite of the point.
"""

from __future__ import annotations

import io
import uuid

import pytest

from cros.core.domain.enums import PublishMode
from cros.core.errors import UnsupportedCapabilityError
from cros.core.ports.publisher import PublishRequest
from cros.infrastructure.fakes import InMemoryStorage
from cros.infrastructure.publishing import AssistedPublisher

pytestmark = pytest.mark.unit

MEDIA_KEY = "clips/x/clip.mp4"
CLIP = uuid.UUID("0f000000-0000-4000-8000-000000000001")
ACCOUNT = uuid.UUID("0a000000-0000-4000-8000-000000000002")


def _request(**overrides: object) -> PublishRequest:
    fields: dict[str, object] = {
        "clip_id": CLIP,
        "account_id": ACCOUNT,
        "platform": "tiktok",
        "media_key": MEDIA_KEY,
        "caption": "Our new running shoe, cut short.",
        "hashtags": ("#ad",),
        "idempotency_key": "key-1",
    }
    fields.update(overrides)
    return PublishRequest(**fields)  # type: ignore[arg-type]


def _storage() -> InMemoryStorage:
    """A bucket with the clip actually in it.

    Not an empty one: ``presigned_url`` refuses a key that does not exist, which
    is right - a link to a file nobody stored is worse than no link - so a test
    against an empty bucket would be testing that refusal rather than the
    package.
    """
    storage = InMemoryStorage()
    storage.put(MEDIA_KEY, io.BytesIO(b"a rendered clip"), content_type="video/mp4")
    return storage


def _publisher(platform: str = "tiktok") -> AssistedPublisher:
    return AssistedPublisher(platform, storage=_storage())


def test_it_declares_assisted_and_not_something_better() -> None:
    """What is verified to work, not what a vendor page implies (SPEC 48).

    A human posting a file by hand works everywhere, today, with no credentials
    on file - which is exactly why this rung is honest and the ones above it
    are not yet.
    """
    assert _publisher().capability() is PublishMode.ASSISTED


def test_automatic_publication_raises_rather_than_returning_a_falsy_result() -> None:
    """A ``PublishResult`` with ``published=False`` is the shape a caller
    forgets to check, and the failure would be a clip recorded as published
    that nobody ever uploaded - straight into the table M7 measures."""
    with pytest.raises(UnsupportedCapabilityError, match="no authorised automatic"):
        _publisher().publish(_request())


def test_the_package_carries_a_link_to_the_file() -> None:
    package = _publisher().prepare_assisted(_request())

    assert "clips/x/clip.mp4" in package.media_url


def test_required_hashtags_are_already_in_the_caption() -> None:
    """A required hashtag is a contractual obligation of the brief - a missing
    ``#ad`` is an undisclosed advertisement - and "remember to add the tags" is
    the instruction people skip at 2am."""
    package = _publisher().prepare_assisted(_request())

    assert package.caption.endswith("#ad")


def test_a_hashtag_already_written_into_the_caption_is_not_repeated() -> None:
    package = _publisher().prepare_assisted(
        _request(caption="Our new shoe #ad", hashtags=("#ad",))
    )

    assert package.caption.count("#ad") == 1


def test_mentions_are_added_too_and_before_the_hashtags() -> None:
    package = _publisher().prepare_assisted(
        _request(caption="Look at this", mentions=("@acme",), hashtags=("#ad",))
    )

    assert package.caption == "Look at this @acme #ad"


def test_an_empty_caption_still_gets_its_required_tags() -> None:
    """The brief stating no caption does not release the obligation to
    disclose."""
    package = _publisher().prepare_assisted(_request(caption="", hashtags=("#ad",)))

    assert package.caption == "#ad"


def test_the_instructions_are_numbered_and_end_by_asking_for_the_url() -> None:
    """The last step is the one the whole measurement chain depends on: a post
    CROS cannot find is a post M7 cannot measure."""
    package = _publisher().prepare_assisted(_request())

    assert len(package.instructions) >= 4
    assert package.instructions[0].startswith("1.")
    assert "URL" in package.instructions[-1]


def test_the_instructions_name_the_platform_being_posted_to() -> None:
    package = _publisher("youtube").prepare_assisted(_request(platform="youtube"))

    assert any("youtube" in line for line in package.instructions)


def test_the_link_is_short_lived_and_the_instructions_say_how_short() -> None:
    """The bucket is never public (SPEC 39), so the link expires - and an
    operator who does not know that discovers it halfway through a download."""
    publisher = AssistedPublisher("tiktok", storage=_storage(), ttl_seconds=1800)

    package = publisher.prepare_assisted(_request())

    assert any("30 minutes" in line for line in package.instructions)
