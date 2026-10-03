"""What the V1 ruleset detector may and may not conclude.

**The one rule this module exists to enforce** is the operator's, stated on
2026-10-03: *ne compte pas les 79 Discord de clipping.net comme 79 corpus
manquants.* A bare word on a page is never a ruleset. The evidence has to be a
named block, or a link we actually hold.

The fixtures below are shortened from real briefs on the live base, which is
why they read oddly: that is what a stripped campaign page looks like.
"""

from __future__ import annotations

from cros.campaign.external_rules.detector import detect
from cros.core.scoring.models import EffectiveRules, RulesetKind, RulesetState

#: The clipping.net footer, verbatim in shape. 79 briefs carry it and not one
#: of them is a rule source - that source states no reference materials at all.
CLIPPING_FOOTER = (
    "Join Dr Squatch x Clipping Campaign | CLIPPING | CLIPPING Beta Clipping Product Blog "
    "Contact Legal Privacy Policy Terms of Service Cookie Policy Verified Campaign Create "
    "viral clips and earn up to $ 80 per 100k views with bounties. Min Views 100,000 Payment "
    "paypal Beta Clipping The #1 platform for clippers. LinkedIn X (Twitter) Discord Instagram "
    "Product Get Paid to Clip For Brands Campaigns Enterprise Start Clipping"
)

#: A contentrewards block, in the shape all 94 of them have: the heading, the
#: labels, then a section header that terminates it.
CONTENT_REWARDS_BLOCK = (
    "$1,000 still up for grabs, plenty of room to join. Reference materials Google Docs "
    "Google Docs Google Drive Content requirements Minimum video length 15s Include "
    "demographic information Top clippers Rank 1 / 34 Creator $2.6K"
)


def test_a_discord_in_a_site_footer_is_not_a_ruleset() -> None:
    """The assertion the whole module is calibrated for."""
    assert detect(campaign_id="c1", brief=CLIPPING_FOOTER) == ()


def test_a_discord_inside_a_reference_block_is_a_ruleset() -> None:
    """Five of these on the live base, and they are real: a brand that puts
    its rules in a Discord has put its rules in a Discord."""
    brief = "Reference materials Google Docs Discord Content requirements Include a CTA"
    found = detect(campaign_id="c2", brief=brief)
    discord = next(r for r in found if r.label == "Discord")
    assert discord.kind is RulesetKind.CHAT
    assert discord.state is RulesetState.UNSUPPORTED


def test_a_chat_is_unsupported_rather_than_unreachable() -> None:
    """There is no document behind an invitation. ``UNREACHABLE`` would imply
    that a retry, or a fetcher, might help - and neither ever will."""
    brief = "Reference materials Discord Top clippers"
    only = detect(campaign_id="c3", brief=brief)[0]
    assert only.state is RulesetState.UNSUPPORTED
    assert only.state is not RulesetState.UNREACHABLE


def test_the_real_block_shape_yields_a_doc_and_a_folder() -> None:
    found = detect(campaign_id="c4", brief=CONTENT_REWARDS_BLOCK)
    kinds = {r.label: r.kind for r in found}
    assert kinds["Google Docs"] is RulesetKind.DOC
    assert kinds["Google Drive"] is RulesetKind.FOLDER
    assert all(r.mandatory for r in found)
    assert all(r.detected_by == "reference_materials_block" for r in found)


def test_four_copies_of_one_label_are_one_ruleset() -> None:
    """A deliberate under-count. Reporting four unread documents rather than
    one changes no decision and makes the card four times longer; the blocker
    is the same either way."""
    brief = "Reference materials Google Docs Google Docs Google Docs Google Docs Top clippers"
    assert len(detect(campaign_id="c5", brief=brief)) == 1


def test_the_block_stops_at_the_next_section_rather_than_eating_the_page() -> None:
    """Every one of the 94 blocks on the live base terminates on one of the
    known headers, median span 23 characters. Without the terminator the span
    would swallow the leaderboard - which names Discord and YouTube."""
    brief = (
        "Reference materials Google Docs Content requirements Include demographic information "
        "Top clippers Rank 1 / 281 Discord Dropbox Notion"
    )
    labels = {r.label for r in detect(campaign_id="c6", brief=brief)}
    assert labels == {"Google Docs"}


def test_a_site_saying_there_is_nothing_does_not_invent_a_ruleset() -> None:
    """Two briefs on the live base. The only negative this module understands."""
    brief = "Reference materials No reference materials provided Top clippers Rank 1"
    assert detect(campaign_id="c7", brief=brief) == ()


def test_that_negative_cannot_remove_a_ruleset_a_link_already_proved() -> None:
    """The direction of error that matters. A heuristic reading of the text
    must never cancel a document we actually hold the address of - the
    operator asked for this explicitly: *jamais supprimer un blocker
    simplement parce qu'une heuristique pense que le corpus est vide.*
    """
    brief = "Reference materials No reference materials provided Top clippers"
    found = detect(
        campaign_id="c8",
        brief=brief,
        materials=[["Google Docs", "https://docs.google.com/document/d/abc"]],
    )
    assert len(found) == 1
    assert found[0].detected_by == "materials_link"


def test_a_link_we_hold_is_stronger_evidence_than_the_text() -> None:
    found = detect(
        campaign_id="c9",
        brief=CONTENT_REWARDS_BLOCK,
        materials=[["Google Docs", "https://docs.google.com/document/d/abc"]],
    )
    by_rule = {r.detected_by for r in found}
    assert "materials_link" in by_rule
    linked = next(r for r in found if r.detected_by == "materials_link")
    assert linked.url == "https://docs.google.com/document/d/abc"
    assert linked.host == "docs.google.com"


def test_a_lookalike_host_does_not_pass_as_google_drive() -> None:
    """Matched on the registrable tail, the way ``web_text._MATERIAL_HOSTS``
    is. ``drive.google.com.evil.test`` is not Drive."""
    found = detect(
        campaign_id="c10",
        brief="",
        materials=[["Drive", "https://drive.google.com.evil.test/x"]],
    )
    assert found[0].kind is RulesetKind.UNKNOWN


def test_an_unrecognised_block_is_still_an_unread_corpus() -> None:
    """Found by the first dry run, not by reading the code: 7 campaigns
    reference ``reachclipping.com``, ``trendstory.io``, ``clipback.fun``,
    ``MP4 file``. Those are brand content sites and raw footage - exactly what
    the block is for - and the label table knew none of them.

    Concluding "no corpus" from "no recognised label" is the one failure mode
    this module may not have.
    """
    brief = "Reference materials reachclipping.com kick.com Content requirements Reshare"
    found = detect(campaign_id="c11", brief=brief)
    assert len(found) == 1
    assert found[0].kind is RulesetKind.UNKNOWN
    assert found[0].detected_by == "reference_materials_block_unrecognised"
    assert "reachclipping.com" in found[0].label


def test_a_brief_with_no_block_at_all_yields_nothing() -> None:
    assert detect(campaign_id="c12", brief="Earn $1 per 1000 views on TikTok.") == ()


def test_detection_is_stable_across_runs_so_two_dry_runs_can_be_diffed() -> None:
    first = detect(campaign_id="c13", brief=CONTENT_REWARDS_BLOCK)
    second = detect(campaign_id="c13", brief=CONTENT_REWARDS_BLOCK)
    assert [r.source_id for r in first] == [r.source_id for r in second]


def test_the_same_document_on_two_campaigns_gets_two_ids() -> None:
    """Ids are per campaign: a Google Doc governing two campaigns is two
    things to read, and one shared id would make the second one disappear."""
    one = detect(campaign_id="a", brief=CONTENT_REWARDS_BLOCK)[0]
    two = detect(campaign_id="b", brief=CONTENT_REWARDS_BLOCK)[0]
    assert one.source_id != two.source_id


def test_what_the_detector_finds_drives_coverage_to_zero() -> None:
    """The join between this module and the score, asserted rather than
    assumed - it is the whole reason the detector exists."""
    from cros.core.domain.rules_spec import RulesSpec

    detected = detect(campaign_id="c14", brief=CONTENT_REWARDS_BLOCK)
    assert EffectiveRules(spec=RulesSpec(), rulesets=detected).coverage == 0
    assert EffectiveRules(spec=RulesSpec()).coverage == 100
