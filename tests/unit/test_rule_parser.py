"""The deterministic parser, and the two defects measuring it exposed.

Every brief fragment here is text from a real page on file 2026-10-05, not a
hypothetical: the contentrewards fragment carries the Unicode bidi isolates the
scrape delivers, and the clipping.net fragments carry the ``up to`` phrasing that
makes a ceiling look exactly like a rate.

The last two tests are regressions on defects this parser shipped with and that
only the measurement harness found - both of them cases where it *answered*
rather than failed, which is why neither showed up as an error anywhere.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from cros.campaign.parsing import grammar
from cros.campaign.parsing.rule_parser import RuleBriefParser
from cros.core.domain.rules_spec import PayoutModel
from cros.core.ports.campaign_source import RawCampaign

#: A contentrewards rate table, bidi isolates and HTML escape included.
_CONTENTREWARDS = (
    "Artist Influence Geezerbomb - All I Got | Multi Edit Type Campaign "
    "Get paid per view to clip. We&#x27;re looking for gaming edits. "
    "Accepting clips Music 8 CPM Join Campaign "
    "YouTube Per 1K views $2.00 Min payout $3.00 Max payout $300.00 "
    "TikTok Per 1K views $1.50 Min payout $3.00 Max payout $300.00 "
    "Budget $ 2,355 ⁦$3,645⁩ remaining"
)

#: A clipping.net listing. One headline ceiling, two bounties at different rates.
_CLIPPING = (
    "Verified Campaign Join EDC Create viral clips and earn up to $ 200 per 100k "
    "views with bounties. Min Views 50,000 Payment usdt Featured Bounties "
    "dj-snake $200/100k whethan $100/100k Platforms: Join Campaign"
)


def _campaign(brief: str, *, source: str = "site:contentrewards") -> RawCampaign:
    return RawCampaign(
        source=source,
        external_id="test",
        url=None,
        title="test",
        raw_brief=brief,
        discovered_at=datetime(2026, 10, 5, tzinfo=UTC),
    )


# --- Normalisation ----------------------------------------------------------


def test_normalise_strips_the_isolates_that_hide_a_budget() -> None:
    """Without this the money pattern misses every bracketed contentrewards figure."""
    text = grammar.normalise(_CONTENTREWARDS)
    assert "⁦" not in text
    assert "$3,645" in text
    # And the escape is decoded, not left as six literal characters.
    assert "We're" in text


# --- Rule 1: a limit is never a rate ----------------------------------------


def test_up_to_is_read_as_a_ceiling_and_not_a_rate() -> None:
    rates = grammar.find_rates(grammar.normalise("earn up to $ 200 per 100k views"))
    assert [r.bound for r in rates] == [grammar.Bound.CAP]


def test_the_same_sentence_without_up_to_is_a_rate() -> None:
    rates = grammar.find_rates(grammar.normalise("earn $ 50 per 100k views"))
    assert [r.bound for r in rates] == [grammar.Bound.EXACT]
    assert rates[0].amount == Decimal("50")
    assert rates[0].basis_views == 100_000


def test_a_budget_figure_is_not_claimable_as_a_rate() -> None:
    """``$3,645 remaining`` is money about the campaign, not money per view."""
    monies = grammar.find_money(grammar.normalise("Budget $ 2,355 ⁦$3,645⁩ remaining"))
    assert all(m.bound is not grammar.Bound.EXACT for m in monies)


# --- Rule 3: the division happens once, at the parser ------------------------


def test_a_per_100k_rate_is_stored_per_thousand_with_its_basis_kept() -> None:
    parsed = RuleBriefParser().parse(
        _campaign("Create viral clips and earn $ 50 per 100k views", source="listing:clipping.net")
    )
    payout = parsed.result.rules.payout
    assert payout.rate == Decimal("0.5")
    assert payout.rate_basis_views == 100_000
    assert payout.model_type is PayoutModel.PER_THOUSAND_VIEWS


def test_a_platform_table_is_read_per_platform() -> None:
    parsed = RuleBriefParser().parse(_campaign(_CONTENTREWARDS))
    rates = {r.platform: r for r in parsed.result.rules.payout.platform_rates}
    assert set(rates) == {"youtube", "tiktok"}
    assert rates["youtube"].rate == Decimal("2.00")
    assert rates["tiktok"].rate == Decimal("1.50")
    # Each platform's own minimum, not its neighbour's.
    assert rates["youtube"].minimum_payout == Decimal("3.00")
    assert rates["youtube"].per_creator_cap == Decimal("300.00")


def test_the_payment_line_wins_over_the_dollar_sign() -> None:
    """``Payment usdt`` beside ``$`` figures; the local model answered USD here."""
    parsed = RuleBriefParser().parse(_campaign(_CLIPPING, source="listing:clipping.net"))
    assert parsed.result.rules.payout.currency == "USDT"


def test_no_model_is_named_and_nothing_is_billed() -> None:
    parsed = RuleBriefParser().parse(_campaign(_CONTENTREWARDS))
    assert parsed.result.model_id is None
    assert parsed.usage.cost.amount == Decimal("0")


# --- Rule 2: every quantity is used or declared ------------------------------


def test_an_unread_quantity_parks_the_campaign() -> None:
    """``8 CPM`` beside the niche is not a rate, and it must not vanish quietly."""
    rules = RuleBriefParser().parse(_campaign(_CONTENTREWARDS)).result.rules
    assert rules.unparsed_clauses
    assert any("CPM" in clause for clause in rules.unparsed_clauses)
    assert rules.requires_human_review()


def test_a_brief_with_no_platform_says_so_rather_than_allowing_everything() -> None:
    rules = (
        RuleBriefParser()
        .parse(_campaign("earn $ 50 per 100k views", source="listing:clipping.net"))
        .result.rules
    )
    assert rules.publication.allowed_platforms == ()
    assert any("platform" in w for w in rules.parser_warnings)


# --- Regressions: the two defects the measurement found ----------------------


def test_a_modifier_outside_a_platform_segment_still_binds() -> None:
    """Segment-local matching read ``up to`` ceilings as rates on 80 of 85 briefs.

    The platform table is matched against the whole text and partitioned by span,
    because a span's meaning depends on text to its left - and a segment boundary
    drawn at a platform name puts the modifier on the other side of it.
    """
    brief = (
        "Create viral clips and earn up to $ 200 per 100k views. "
        "Platforms: TikTok YouTube Join Campaign"
    )
    parsed = RuleBriefParser().parse(_campaign(brief, source="listing:clipping.net"))
    payout = parsed.result.rules.payout
    assert payout.rate is None, "a ceiling became a rate again"
    assert not payout.is_quantified


def test_a_capped_rate_does_not_fill_the_total_earnings_cap() -> None:
    """``per_creator_cap`` is the most one creator can earn, not a rate ceiling.

    Filling it from ``earn up to $200 per 100k views`` agreed with the reference
    on 2 of 11 briefs; the other 9 were this confusion. The ceiling now stays
    unclaimed, which sends it to ``unparsed_clauses`` and to a person.
    """
    brief = "Create viral clips and earn up to $ 200 per 100k views with bounties."
    rules = RuleBriefParser().parse(_campaign(brief, source="listing:clipping.net")).result.rules
    assert rules.payout.per_creator_cap is None
    assert any("200" in clause for clause in rules.unparsed_clauses)


def test_the_lowest_stated_rate_wins_not_the_first_printed() -> None:
    """Two bounties, and document order must not decide what the campaign pays."""
    parsed = RuleBriefParser().parse(_campaign(_CLIPPING, source="listing:clipping.net"))
    payout = parsed.result.rules.payout
    # whethan $100/100k is the lower of the two: $1.00 per thousand.
    assert payout.rate == Decimal("1")
    assert payout.rate_basis_views == 100_000


# --- Selection ---------------------------------------------------------------


def test_the_rules_strategy_is_selectable_and_auto_never_picks_it() -> None:
    """A parser that reads half a brief by design is chosen, never fallen into.

    ``auto`` resolves on the provider - local gets ``sectioned``, hosted gets
    ``single`` - and neither branch may resolve to ``rules``, because what this
    parser leaves for a human is a thing an operator has to know they accepted.
    """
    from cros.core.config import LLM_PARSE_STRATEGIES, Settings

    assert "rules" in LLM_PARSE_STRATEGIES

    named = Settings(llm_parse_strategy="rules", anthropic_api_key="k")
    assert named.parse_strategy() == "rules"

    for provider, model in (("ollama", "llama3.1"), ("anthropic", "claude-opus-5")):
        auto = Settings(
            llm_parse_strategy="auto",
            llm_provider=provider,
            llm_model=model,
            anthropic_api_key="k",
        )
        assert auto.parse_strategy() != "rules"


# --- Platforms: a name is not a permission -----------------------------------


def test_a_platform_inside_a_url_is_not_a_permission() -> None:
    """The advertiser's own account link grants nothing."""
    text = grammar.normalise(
        "FOLLOW AiXFunded X :https://x.com/AiXFunded Facebook:https://www.facebook.com/x"
    )
    assert grammar.find_platforms(text) == ()


def test_a_navigation_menu_is_not_a_permission() -> None:
    """clipping.net serves this menu on every campaign page it has."""
    text = grammar.normalise(
        "TikTok Guide YouTube Shorts Guide Instagram Reels Guide X/Twitter Guide"
    )
    assert grammar.find_platforms(text) == ()


def test_an_explicit_grant_still_counts() -> None:
    text = grammar.normalise("Platforms: TikTok and YouTube Shorts")
    assert set(grammar.find_platforms(text)) == {"tiktok", "youtube"}


def test_no_rate_is_priced_for_a_platform_the_brief_does_not_grant() -> None:
    """One definition of "a platform is named here", shared by both readers.

    When the rate table had its own copy of the platform scan, it priced
    ``twitter`` from a navigation menu on a clipping.net campaign whose platform
    list - correctly - did not contain it. A spec that grants no platform and
    prices one is incoherent in a way no single field shows.
    """
    brief = (
        "X/Twitter Guide Podcast Clipping Guide Join EDC Create viral clips and "
        "earn $ 50 per 100k views. Min Views 50,000"
    )
    rules = RuleBriefParser().parse(_campaign(brief, source="listing:clipping.net")).result.rules
    priced = {r.platform for r in rules.payout.platform_rates}
    assert priced <= set(rules.publication.allowed_platforms)
    assert "twitter" not in priced
