"""What a campaign is called, on the two surfaces that show one to a person.

These are small, and they exist because the answers used to live twice: the
board store and the alert store each had their own `site_name_of`, and the
summary was printed raw on both. A rule with two homes drifts, and the way it
drifts is that one surface is fixed and the other is not - which is exactly what
happened to the payout unit a card prints.
"""

from __future__ import annotations

import pytest

from cros.infrastructure.postgres.models import Campaign
from cros.infrastructure.postgres.presentation import site_name_of, summary_for_a_person

pytestmark = pytest.mark.unit


def _campaign(*, source: str = "listing:clipping.net", **extra: object) -> Campaign:
    return Campaign(source=source, extra=dict(extra))


class TestWhatToCallTheSite:
    def test_a_recorded_display_name_wins(self) -> None:
        assert site_name_of(_campaign(site_name="Content Rewards")) == "Content Rewards"

    def test_otherwise_the_tail_of_the_source(self) -> None:
        assert site_name_of(_campaign()) == "clipping.net"
        assert site_name_of(_campaign(source="site:whop")) == "whop"

    def test_a_source_with_no_prefix_is_its_own_answer(self) -> None:
        assert site_name_of(_campaign(source="email")) == "email"

    def test_never_blank(self) -> None:
        """A campaign whose origin the operator cannot see is one they cannot
        sanity-check, so there is no path here that returns nothing."""
        assert site_name_of(_campaign(source="", site_name="  ")) == "unknown"


class TestTheSummaryUnderTheTitle:
    def test_the_sites_boilerplate_comes_off(self) -> None:
        """On a thin page the model's summary is the page's own title, and the
        title is the one the heading above it has just been trimmed of."""
        assert (
            summary_for_a_person(
                "Join CSGORoll x Clipping Campaign | CLIPPING | CLIPPING",
                url="https://clipping.net/c/csgoroll",
            )
            == "Join CSGORoll x Clipping Campaign"
        )

    def test_a_real_summary_is_left_exactly_as_written(self) -> None:
        summary = "Pays $1.50 per 1000 views on TikTok and YouTube; music edits only."

        assert summary_for_a_person(summary, url="https://clipping.net/c/x") == summary

    def test_no_url_means_no_opinion(self) -> None:
        """A brief from a mailbox or from Drive has no host to compare against,
        and guessing one from the source string would be inventing the answer."""
        assert summary_for_a_person("Fwd: brief | CLIPPING", url=None) == "Fwd: brief | CLIPPING"

    def test_an_empty_summary_stays_empty(self) -> None:
        assert summary_for_a_person("", url="https://clipping.net/c/x") == ""
