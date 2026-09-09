"""A campaign that pays differently on each platform.

**The shape that parked a hundred campaigns.** A brief says TikTok $1.75 per
thousand, Instagram $1.50, YouTube $1.75, each with its own minimum - three
numbers where ``PayoutTerms`` had one field. The parser did the only honest
thing available to it: left ``rate`` empty and copied the three lines into
``unparsed_clauses``. That made the payout unquantified, which parked the
campaign for a human. Every multi-platform campaign, every time, and they are
the normal kind of clipping campaign.

The terms were never wrong and the parser was never wrong. There was no box.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from cros.core.domain.rules_spec import PayoutModel, PayoutTerms, PlatformRate

pytestmark = pytest.mark.unit

#: The real campaign this was found on, as its page states it.
CLIPPING_CULTURE = [
    {"platform": "TikTok", "rate": "1.75", "minimum_payout": "3.50"},
    {"platform": "Instagram", "rate": "1.50", "minimum_payout": "4.50"},
    {"platform": "YouTube", "rate": "1.75", "minimum_payout": "5.25"},
]


def _terms(**kwargs: object) -> PayoutTerms:
    base: dict[str, object] = {"model_type": PayoutModel.PER_THOUSAND_VIEWS}
    base.update(kwargs)
    return PayoutTerms(**base)  # type: ignore[arg-type]


class TestTheCaseThisExistsFor:
    def test_three_platform_rates_make_a_quantified_payout(self) -> None:
        """Before this, the same brief was unquantified and parked."""
        terms = _terms(platform_rates=CLIPPING_CULTURE)

        assert terms.is_quantified

    def test_each_platform_keeps_its_own_rate(self) -> None:
        terms = _terms(platform_rates=CLIPPING_CULTURE)

        assert terms.rate_on("tiktok") == Decimal("1.75")
        assert terms.rate_on("instagram") == Decimal("1.50")
        assert terms.rate_on("youtube") == Decimal("1.75")

    def test_a_brief_writing_ig_reels_still_means_instagram(self) -> None:
        """A brief's surface form and an account's value are different words
        for one platform, and comparing them raw is what broke the risk gate
        on the first real brief."""
        terms = _terms(platform_rates=[{"platform": "IG Reels", "rate": "1.50"}])

        assert terms.platform_rates[0].platform == "instagram"
        assert terms.rate_on("instagram") == Decimal("1.50")


class TestTheRateTheEngineSees:
    """Filled here so no call site in the economic engine had to change."""

    def test_the_flat_rate_becomes_the_worst_platform(self) -> None:
        """A campaign that clears break-even at its worst platform clears it
        everywhere. The highest would price it off a platform CROS might not
        even publish to."""
        assert _terms(platform_rates=CLIPPING_CULTURE).rate == Decimal("1.50")

    def test_the_minimum_travels_with_the_rate_it_belongs_to(self) -> None:
        """A threshold from one platform beside a rate from another is a
        campaign nobody could reproduce from the brief."""
        terms = _terms(platform_rates=CLIPPING_CULTURE)

        assert terms.minimum_payout == Decimal("4.50")

    def test_a_stated_flat_rate_is_never_overwritten(self) -> None:
        terms = _terms(rate=Decimal("9.00"), platform_rates=CLIPPING_CULTURE)

        assert terms.rate == Decimal("9.00")

    def test_a_stated_minimum_is_never_overwritten(self) -> None:
        terms = _terms(platform_rates=CLIPPING_CULTURE, minimum_payout=Decimal("1.00"))

        assert terms.minimum_payout == Decimal("1.00")

    def test_an_unknown_platform_gets_the_conservative_answer(self) -> None:
        terms = _terms(platform_rates=CLIPPING_CULTURE)

        assert terms.rate_on("snapchat") == Decimal("1.50")


class TestNothingElseChanged:
    def test_a_single_rate_campaign_is_untouched(self) -> None:
        terms = _terms(rate=Decimal("6.00"))

        assert terms.rate == Decimal("6.00")
        assert terms.platform_rates == ()
        assert terms.is_quantified

    def test_a_campaign_stating_nothing_is_still_unquantified(self) -> None:
        """The whole point of the original rule, and it survives."""
        assert not PayoutTerms().is_quantified
        assert not _terms().is_quantified

    def test_a_negative_rate_is_still_refused(self) -> None:
        with pytest.raises(ValueError):
            PlatformRate(platform="tiktok", rate=Decimal("-1"))

    def test_a_platform_with_no_name_is_refused(self) -> None:
        with pytest.raises(ValueError):
            PlatformRate(platform="", rate=Decimal("1"))

    def test_a_ladder_is_unaffected_by_any_of_this(self) -> None:
        terms = PayoutTerms(
            model_type=PayoutModel.TIERED,
            tiers=[{"min_views": 0, "rate": "1"}],  # type: ignore[list-item]
            tier_basis="MARGINAL",  # type: ignore[arg-type]
        )

        assert terms.is_quantified
        assert terms.rate is None
