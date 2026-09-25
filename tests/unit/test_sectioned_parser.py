"""The sectioned brief parser, and the inventions it is built to refuse.

Every assertion here is a defect that was measured against ``llama3.1:8b`` on a
real contentrewards page on 2026-09-21, not a hypothetical. The page is in
``_PAGE`` and the answers queued below are, in shape, the answers the model
actually gave.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from cros.campaign.parsing.sectioned_parser import SectionedBriefParser
from cros.campaign.parsing.sections import SECTIONED_PARSER_VERSION, SECTIONS
from cros.core.domain.rules_spec import PayoutModel
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.ports.campaign_source import RawCampaign
from cros.infrastructure.fakes.providers import FakeLLMClient

_PAGE = (
    "REN.Y.C Music Clipping | $10k Budget | $1 CPM by Propaganda. "
    "Your job is to clip moments from her music videos for TikTok, Instagram "
    "Reels and YouTube Shorts. Use the official sound, tag @ren.y.c, and point "
    "viewers to her Spotify. "
    "YouTube Per 1K views $1.00 Min payout $1.00 Max payout $300.00 "
    "Instagram Per 1K views $1.00 Min payout $1.00 Max payout $300.00 "
    "TikTok Per 1K views $1.00 Min payout $1.00 Max payout $300.00 "
    "Budget $ 9,713 $287 remaining. "
    "Content requirements Add link in bio https://open.spotify.com/artist/4fUvX "
    "Views Submissions Sep 13 Sep 15 Sep 17 Sep 19"
)


def _campaign(*, advertiser: str | None = None) -> RawCampaign:
    return RawCampaign(
        source="site:contentrewards",
        external_id="renyc-1",
        url="https://www.contentrewards.com/c/renyc",
        title="REN.Y.C Music Clipping | $10k Budget | $1 CPM",
        raw_brief=_PAGE,
        discovered_at=datetime(2026, 9, 21, tzinfo=UTC),
        advertiser=advertiser,
    )


def _payout_answer(**overrides: object) -> dict[str, object]:
    answer: dict[str, object] = {
        "payout_model": "PER_THOUSAND_VIEWS",
        "currency": "USD",
        "rate": None,
        "platform_rates": [
            {
                "platform": platform,
                "rate": 1.0,
                "minimum_payout": 1.0,
                "per_creator_cap": 300.0,
                "minimum_views": None,
            }
            for platform in ("youtube", "instagram", "tiktok")
        ],
        "pool_total": 9713,
        "minimum_payout": 1.0,
        "per_creator_cap": 300.0,
        "minimum_views": None,
        "payment_delay_days": None,
        "tiers": [],
        "tier_basis": "UNKNOWN",
    }
    answer.update(overrides)
    return answer


def _content_answer(**overrides: object) -> dict[str, object]:
    answer: dict[str, object] = {
        "min_duration_s": None,
        "max_duration_s": None,
        "required_hashtags": [],
        "forbidden_hashtags": [],
        "required_mentions": ["@ren.y.c"],
        "required_cta": "Add link in bio https://open.spotify.com/artist/4fUvX",
        "required_disclosure": None,
        "forbidden_content": [],
        "music_usage": "Use the official sound",
        "watermark_required": None,
        "modification_policy": "UNKNOWN",
    }
    answer.update(overrides)
    return answer


def _publication_answer(**overrides: object) -> dict[str, object]:
    answer: dict[str, object] = {
        "allowed_platforms": ["youtube", "instagram", "tiktok"],
        "max_posts_per_account": None,
        "max_posts_per_day": None,
        "starts_at": None,
        "ends_at": None,
        "submission_deadline": None,
        "submission_url": None,
        "requires_original_account": None,
    }
    answer.update(overrides)
    return answer


def _audience_answer(**overrides: object) -> dict[str, object]:
    answer: dict[str, object] = {
        "countries": [],
        "languages": [],
        "niches": [],
        "min_followers": None,
        "max_followers": None,
        "min_account_age_days": None,
    }
    answer.update(overrides)
    return answer


def _summary_answer(**overrides: object) -> dict[str, object]:
    answer: dict[str, object] = {
        "advertiser": "Propaganda",
        "category": "Music",
        "summary": "Clip REN.Y.C's music videos for short-form platforms.",
        "unparsed_clauses": [],
    }
    answer.update(overrides)
    return answer


def _client(
    *,
    payout: dict[str, object] | None = None,
    content: dict[str, object] | None = None,
    publication: dict[str, object] | None = None,
    audience: dict[str, object] | None = None,
    summary: dict[str, object] | None = None,
) -> FakeLLMClient:
    client = FakeLLMClient()
    client.queue_json(payout if payout is not None else _payout_answer())
    client.queue_json(content if content is not None else _content_answer())
    client.queue_json(publication if publication is not None else _publication_answer())
    client.queue_json(audience if audience is not None else _audience_answer())
    client.queue_json(summary if summary is not None else _summary_answer())
    return client


def test_one_call_per_section_each_carrying_its_own_schema() -> None:
    client = _client()
    SectionedBriefParser(client).parse(_campaign())

    assert len(client.calls) == len(SECTIONS)
    assert [call.metadata["section"] for call in client.calls] == [s.name for s in SECTIONS]
    # The grammar is what keeps a small model inside the answer's shape, so
    # every section must carry a schema - and its own, not the whole spec's.
    schemas = [call.json_schema for call in client.calls]
    assert all(schema is not None for schema in schemas)
    assert len({id(schema) for schema in schemas}) == len(SECTIONS)


def test_the_figures_on_the_page_reach_the_spec() -> None:
    result = SectionedBriefParser(_client()).parse(_campaign()).result
    payout = result.rules.payout

    assert payout.model_type is PayoutModel.PER_THOUSAND_VIEWS
    assert payout.pool_total == Decimal("9713")
    assert payout.per_creator_cap == Decimal("300.0")
    assert {rate.platform for rate in payout.platform_rates} == {
        "tiktok",
        "instagram",
        "youtube",
    }
    assert all(rate.rate == Decimal("1.0") for rate in payout.platform_rates)
    assert result.rules.content.required_mentions == ("@ren.y.c",)
    assert result.rules.publication.allowed_platforms == ("instagram", "tiktok", "youtube")
    assert result.parser_version == SECTIONED_PARSER_VERSION


def test_a_flat_rate_never_becomes_an_invented_ladder() -> None:
    """Measured: nine bands at powers of ten, all at the flat rate.

    ``tiers`` is a required array in the schema, and a model with nothing to put
    in it invents something. Left through, ``RulesSpec`` refuses the whole spec
    - so every other section's correct answer is lost to one bad array.
    """
    invented = [{"min_views": 1000 * 10**n, "rate": 1.0} for n in range(9)]
    result = (
        SectionedBriefParser(_client(payout=_payout_answer(tiers=invented)))
        .parse(_campaign())
        .result
    )

    assert result.rules.payout.tiers == ()
    assert result.rules.payout.rate == Decimal("1.0")


def test_a_real_ladder_survives_when_the_page_says_tiered() -> None:
    result = (
        SectionedBriefParser(
            _client(
                payout=_payout_answer(
                    payout_model="TIERED",
                    platform_rates=[],
                    rate=None,
                    tiers=[
                        {"min_views": 0, "rate": 0.5},
                        {"min_views": 100_000, "rate": 1.5},
                    ],
                    tier_basis="MARGINAL",
                )
            )
        )
        .parse(_campaign())
        .result
    )

    assert [tier.min_views for tier in result.rules.payout.tiers] == [0, 100_000]


def test_a_mention_is_not_a_required_hashtag() -> None:
    """Measured: "@ren.y.c" answered into both lists.

    Enforced as a hashtag it becomes text every post is checked for and no post
    carries.
    """
    result = (
        SectionedBriefParser(
            _client(content=_content_answer(required_hashtags=["@ren.y.c", "#renyc"]))
        )
        .parse(_campaign())
        .result
    )

    assert result.rules.content.required_hashtags == ("#renyc",)
    assert result.rules.content.required_mentions == ("@ren.y.c",)


def test_a_date_whose_year_the_page_never_printed_is_dropped() -> None:
    """Measured: a chart axis reading "Sep 13 Sep 15" became ``2023-09-13``."""
    result = (
        SectionedBriefParser(_client(publication=_publication_answer(starts_at="2023-09-13")))
        .parse(_campaign())
        .result
    )

    assert result.rules.publication.starts_at is None


def test_a_date_the_page_does_print_is_kept() -> None:
    campaign = _campaign()
    dated = RawCampaign(
        source=campaign.source,
        external_id=campaign.external_id,
        url=campaign.url,
        title=campaign.title,
        raw_brief=campaign.raw_brief + " Campaign closes 2026-10-31.",
        discovered_at=campaign.discovered_at,
        advertiser=campaign.advertiser,
    )
    result = (
        SectionedBriefParser(_client(publication=_publication_answer(ends_at="2026-10-31")))
        .parse(dated)
        .result
    )

    assert result.rules.publication.ends_at == "2026-10-31"


def test_a_leftover_that_restates_a_captured_field_is_not_a_leftover() -> None:
    """A non-empty ``unparsed_clauses`` parks the campaign in front of a person.

    So a clause repeating the CTA an earlier section already holds must not
    count as something nobody understood.
    """
    result = (
        SectionedBriefParser(
            _client(
                summary=_summary_answer(
                    unparsed_clauses=[
                        "Add link in bio https://open.spotify.com/artist/4fUvX",
                        "Clips must be submitted before the artist's tour ends.",
                    ]
                )
            )
        )
        .parse(_campaign())
        .result
    )

    assert result.rules.unparsed_clauses == (
        "Clips must be submitted before the artist's tour ends.",
    )


def test_a_failed_section_is_named_and_the_rest_of_the_parse_stands() -> None:
    client = FakeLLMClient()
    client.queue_json(_payout_answer())
    client.queue_response("I cannot answer that.")  # content: not JSON
    client.queue_json(_publication_answer())
    client.queue_json(_audience_answer())
    client.queue_json(_summary_answer())

    result = SectionedBriefParser(client).parse(_campaign()).result

    assert result.rules.payout.pool_total == Decimal("9713")
    assert any("'content'" in warning for warning in result.rules.parser_warnings)
    assert result.rules.requires_human_review()


def test_an_unusable_payout_answer_refuses_the_whole_parse() -> None:
    """Silence about the payout reads as "no rate stated", which is a lie here."""
    client = FakeLLMClient()
    client.queue_response("nope")

    with pytest.raises(ProviderError):
        SectionedBriefParser(client).parse(_campaign())


def test_a_provider_outage_propagates_and_writes_nothing() -> None:
    client = FakeLLMClient(fail_with=ProviderUnavailableError("the server is down"))

    with pytest.raises(ProviderUnavailableError):
        SectionedBriefParser(client).parse(_campaign())


def test_the_ingress_advertiser_survives_a_section_that_omits_it() -> None:
    result = (
        SectionedBriefParser(_client(summary=_summary_answer(advertiser=None)))
        .parse(_campaign(advertiser="Propaganda LLC"))
        .result
    )

    assert result.rules.advertiser == "Propaganda LLC"


def test_the_parse_is_one_priced_operation_however_many_calls_it_took() -> None:
    call = SectionedBriefParser(_client()).parse(_campaign())

    assert call.usage.units["llm_calls"] == len(SECTIONS)
    # Five scripted calls at 0.0015 each.
    assert call.usage.cost.amount == Decimal("0.0075")
    assert call.usage.units["input_tokens"] == 100 * len(SECTIONS)
    assert call.result.model_id == "fake-llm-v1"


def test_a_platform_cros_does_not_publish_to_is_dropped_and_named() -> None:
    """Measured: facebook's $0.75 filed under ``instagram``.

    The page prints Instagram / TikTok / YouTube at $1.00 and facebook at $0.75.
    With a three-name enum the grammar left the model no way to say "facebook",
    so it picked the nearest name - and the spec claimed Instagram pays both.
    """
    rates = [
        {
            "platform": platform,
            "rate": rate,
            "minimum_payout": 28.0,
            "per_creator_cap": 105.0,
            "minimum_views": None,
        }
        for platform, rate in (
            ("instagram", 1.0),
            ("tiktok", 1.0),
            ("youtube", 1.0),
            ("other", 0.75),
        )
    ]
    result = (
        SectionedBriefParser(_client(payout=_payout_answer(platform_rates=rates)))
        .parse(_campaign())
        .result
    )

    payout = result.rules.payout
    assert {rate.platform for rate in payout.platform_rates} == {
        "instagram",
        "tiktok",
        "youtube",
    }
    assert all(rate.rate == Decimal("1.0") for rate in payout.platform_rates)
    assert any("does not publish to" in warning for warning in result.rules.parser_warnings)


def test_a_platform_named_twice_keeps_the_lower_rate_and_says_so() -> None:
    rates = [
        {
            "platform": "instagram",
            "rate": rate,
            "minimum_payout": 28.0,
            "per_creator_cap": 105.0,
            "minimum_views": None,
        }
        for rate in (1.0, 0.75)
    ]
    result = (
        SectionedBriefParser(_client(payout=_payout_answer(platform_rates=rates)))
        .parse(_campaign())
        .result
    )

    rates_out = result.rules.payout.platform_rates
    assert len(rates_out) == 1
    assert rates_out[0].rate == Decimal("0.75")
    assert any("two different rates" in warning for warning in result.rules.parser_warnings)


def test_other_never_reaches_the_allowed_platforms() -> None:
    result = (
        SectionedBriefParser(
            _client(
                publication=_publication_answer(allowed_platforms=["tiktok", "other", "instagram"])
            )
        )
        .parse(_campaign())
        .result
    )

    assert result.rules.publication.allowed_platforms == ("instagram", "tiktok")


# =============================================================================
# The rate's unit - measured 2026-09-25 against clipping.net
# =============================================================================


def test_a_rate_printed_per_100k_is_divided_into_a_rate_per_thousand() -> None:
    """The defect this exists for. Every clipping.net page prints "earn up to
    $80 per 100k views"; llama3.1:8b converted that correctly on six real
    campaigns out of eleven and left 80, 60 and 50 standing on the other five -
    a hundred times the true rate, on the figure every downstream number is
    built from. The model now reports the two printed facts and the division
    happens here, the same way every time."""
    answer = _payout_answer(rate=80, rate_per_views=100000, platform_rates=[])

    result = SectionedBriefParser(_client(payout=answer)).parse(_campaign()).result

    assert result.rules.payout.rate == Decimal("0.8")
    # The words on the page, kept so the figure can be traced back to them.
    assert result.rules.payout.rate_basis_views == 100000


def test_a_rate_printed_per_thousand_is_left_alone() -> None:
    answer = _payout_answer(rate=1.5, rate_per_views=1000, platform_rates=[])

    result = SectionedBriefParser(_client(payout=answer)).parse(_campaign()).result

    assert result.rules.payout.rate == Decimal("1.5")


def test_a_rate_with_no_stated_unit_is_read_as_per_thousand() -> None:
    """What every brief parsed before this meant, and what the schema's own
    wording said. The ceiling below is what catches the case where that
    assumption is wrong by a hundred."""
    answer = _payout_answer(rate=2.0, rate_per_views=None, platform_rates=[])

    result = SectionedBriefParser(_client(payout=answer)).parse(_campaign()).result

    assert result.rules.payout.rate == Decimal("2")


def test_an_implausible_rate_leaves_the_payout_unquantified() -> None:
    """The net under the conversion. $80 per *thousand* views is not a clipping
    rate, it is a unit that was not understood - and an absent rate parks the
    campaign for a human, which is what CROS already does with a brief that
    states no rate at all. A wrong one would reach the card instead."""
    answer = _payout_answer(rate=80, rate_per_views=1000, platform_rates=[])

    result = SectionedBriefParser(_client(payout=answer)).parse(_campaign()).result

    assert result.rules.payout.rate is None


def test_each_platform_rate_carries_its_own_printed_unit() -> None:
    """A page that prints "$80 per 100k" per platform misleads exactly as badly
    as one that prints it once, and ``_rate_from_platforms`` would take the
    wrong figure as the campaign's own."""
    rates = [
        {
            "platform": platform,
            "rate": 160,
            "rate_per_views": 100000,
            "minimum_payout": None,
            "per_creator_cap": None,
            "minimum_views": None,
        }
        for platform in ("tiktok", "youtube")
    ]
    answer = _payout_answer(rate=None, platform_rates=rates)

    result = SectionedBriefParser(_client(payout=answer)).parse(_campaign()).result

    assert [r.rate for r in result.rules.payout.platform_rates] == [
        Decimal("1.6"),
        Decimal("1.6"),
    ]
    assert result.rules.payout.rate == Decimal("1.6")
