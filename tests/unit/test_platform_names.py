"""A brief says "YouTube Shorts"; an account says "youtube".

Both gates that read a brief's platform list compared it to CROS's own
vocabulary with ``in``, and the first real brief that reached them produced two
wrong answers at once: the risk gate raised ``platform_not_permitted`` HIGH
against the only channel the operator owns, and the eligibility gate ruled that
channel ineligible - which is terminal.

The tests below are in two halves, and the second matters as much as the first:
what the mapping recognises, and what it refuses to guess at.
"""

from __future__ import annotations

import pytest

from cros.core.domain.platforms import (
    INSTAGRAM,
    TIKTOK,
    YOUTUBE,
    canonical_platform,
    permits_platform,
)

pytestmark = pytest.mark.unit


class TestWhatItRecognises:
    @pytest.mark.parametrize(
        ("written", "expected"),
        [
            ("YouTube Shorts", YOUTUBE),
            ("youtube shorts", YOUTUBE),
            ("YouTube", YOUTUBE),
            ("YT Shorts", YOUTUBE),
            ("Shorts", YOUTUBE),
            ("youtube-shorts", YOUTUBE),
            ("TikTok", TIKTOK),
            ("tik tok", TIKTOK),
            ("Instagram Reels", INSTAGRAM),
            ("IG Reels", INSTAGRAM),
            ("reels", INSTAGRAM),
            ("  YOUTUBE  ", YOUTUBE),
        ],
    )
    def test_a_surface_form_resolves_to_the_platform(self, written: str, expected: str) -> None:
        assert canonical_platform(written) == expected

    def test_the_brief_that_started_it(self) -> None:
        assert permits_platform(("YouTube Shorts",), "youtube")


class TestWhatItRefusesToGuess:
    def test_an_unknown_platform_is_tidied_and_left_alone(self) -> None:
        """Not a sentinel, and not a near-match.

        Returning the tidied original keeps the unrecognised case honest: two
        briefs that both say Snapchat agree with each other, and neither agrees
        with a YouTube channel. A similarity score would eventually decide that
        a platform which is *nearly* the right one is the right one, and the
        cost of being wrong is posting where the brief does not pay.
        """
        assert canonical_platform("Snapchat Spotlight") == "snapchat spotlight"
        assert not permits_platform(("Snapchat Spotlight",), "youtube")

    def test_a_different_platform_is_still_a_different_platform(self) -> None:
        assert not permits_platform(("TikTok",), "youtube")
        assert not permits_platform(("YouTube Shorts",), "tiktok")

    def test_an_empty_list_is_not_answered_here(self) -> None:
        """Silence means different things to the two gates that ask.

        The risk gate reads it as "no constraint to check" and the eligibility
        gate as "nothing to fail against". Answering it here would give one of
        them the other's meaning.
        """
        assert permits_platform((), "youtube") is False
