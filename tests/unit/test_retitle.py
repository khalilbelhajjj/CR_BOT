"""Which stored titles the repair pass would touch, and which it leaves alone.

The decision is pure - ``(id, title, url)`` in, repairs out - so these run
without a database. What they hold down is the boundary of a pass that rewrites
the line an operator identifies a campaign by: a trim that reaches one segment
too far is not a cosmetic bug, it is a campaign nobody recognises on the board.
"""

from __future__ import annotations

import uuid

import pytest

from cros.campaign.discovery.retitle import TITLE_AS_GIVEN, pending_retitlings

pytestmark = pytest.mark.unit

CLIPPING = "https://clipping.net/c/drake"


def _id() -> uuid.UUID:
    return uuid.uuid4()


class TestWhatGetsTrimmed:
    def test_the_site_name_twice_is_the_defect_this_exists_for(self) -> None:
        campaign = _id()

        repairs = pending_retitlings(
            [(campaign, "Join Drake Campaign | CLIPPING | CLIPPING", CLIPPING)]
        )

        assert len(repairs) == 1
        assert repairs[0].campaign_id == campaign
        assert repairs[0].was == "Join Drake Campaign | CLIPPING | CLIPPING"
        assert repairs[0].now == "Join Drake Campaign"

    def test_a_title_that_is_already_clean_is_not_a_repair(self) -> None:
        assert pending_retitlings([(_id(), "Join Drake Campaign", CLIPPING)]) == ()

    def test_a_word_that_merely_contains_the_site_name_stays(self) -> None:
        """ "Dear Van Gogh Clip" is a campaign, not boilerplate."""
        assert pending_retitlings([(_id(), "Dear Van Gogh Clip", CLIPPING)]) == ()

    def test_only_rows_needing_it_come_back(self) -> None:
        dirty, clean = _id(), _id()

        repairs = pending_retitlings(
            [
                (dirty, "Join EDC x Clipping Campaign | CLIPPING", CLIPPING),
                (clean, "Social Commerce News (Podcast)", "https://contentrewards.com/c/1"),
            ]
        )

        assert [repair.campaign_id for repair in repairs] == [dirty]


class TestWhatIsLeftAlone:
    def test_a_campaign_with_no_url_is_not_guessed_at(self) -> None:
        """A Drive brief's title is a file name and a mailbox brief's is a
        subject line. Neither carries a site's boilerplate, and neither has a
        host to compare against - so the pass does not touch them at all."""
        assert pending_retitlings([(_id(), "brief - CLIPPING.pdf", None)]) == ()
        assert pending_retitlings([(_id(), "Fwd: campaign brief", "")]) == ()

    def test_a_title_that_is_only_the_site_name_is_kept(self) -> None:
        """A poor title is still the one the page gave, and an empty one is
        worse. ``without_site_name`` refuses to take the last segment; this
        asserts the pass inherits that rather than working around it."""
        assert pending_retitlings([(_id(), "CLIPPING", CLIPPING)]) == ()


def test_the_given_title_has_one_key_and_it_is_stable() -> None:
    """The key is what makes the trim reversible without a fetch, so it is
    named once and asserted rather than spelled out at each call site."""
    assert TITLE_AS_GIVEN == "title_as_given"
