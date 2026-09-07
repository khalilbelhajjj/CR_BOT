"""The operator's halal standard, as encoded in the shipped policy file.

Unlike :mod:`tests.unit.test_ethical_gate`, which builds synthetic policies to
test the *machinery*, this reads the real ``ethical_policy.yaml``. What it holds
down is a set of editorial decisions that are easy to break with one careless
pattern:

* the four settled categories refuse **terminally**, because REJECT is what
  "no brief makes this acceptable" means;
* the five contested ones ask a **human**, because a system that quietly
  decided a disputed question of somebody's religion on their behalf would be
  overstepping - and because one of them is currently the operator's best
  campaign;
* and none of them fires on an ordinary clipping brief, because a false REJECT
  is terminal and kills a campaign nobody can release.

The last point is the expensive one and is why the real briefs on file were run
through these patterns before they shipped. That run found the bug in
``leveraged_trading``: `funded\\s+account\\b` cannot match "funded accounts",
so a prop firm passed the prop-firm filter.
"""

from __future__ import annotations

import pytest

from cros.core.domain.enums import Verdict
from cros.core.ethical import evaluate
from cros.core.policies.loader import load_policy

pytestmark = pytest.mark.unit

POLICY = load_policy()

#: The categories added on 2026-09-07 for the operator's own standard.
SETTLED = ("alcohol", "gambling", "riba", "pork_and_non_halal_food")
CONTESTED = (
    "leveraged_trading",
    "speculative_assets",
    "conventional_insurance",
    "tobacco_and_vaping",
    "immodest_content",
)


def _verdict(text: str) -> Verdict:
    return evaluate(text, policy=POLICY).verdict


def _matched(text: str) -> set[str]:
    return {c.id for c in POLICY.categories if c.match(text)}


class TestTheCategoriesExistAndAreGraded:
    def test_every_halal_category_is_in_the_shipped_policy(self) -> None:
        present = {c.id for c in POLICY.categories}
        missing = set(SETTLED + CONTESTED) - present

        assert not missing, f"the policy file lost: {missing}"

    @pytest.mark.parametrize("category_id", SETTLED)
    def test_what_is_settled_refuses_terminally(self, category_id: str) -> None:
        category = next(c for c in POLICY.categories if c.id == category_id)

        assert category.verdict is Verdict.REJECT

    @pytest.mark.parametrize("category_id", CONTESTED)
    def test_what_is_contested_asks_a_human(self, category_id: str) -> None:
        """The design decision this file exists to protect. Scholars differ on
        every one of these, and CROS is not the thing that settles it."""
        category = next(c for c in POLICY.categories if c.id == category_id)

        assert category.verdict is Verdict.REVIEW_REQUIRED


class TestWhatIsRefused:
    @pytest.mark.parametrize(
        "brief",
        [
            "Clip our craft beer brand's brewery tour footage",
            "Promote our new vodka cocktails on TikTok",
            "Online casino affiliate campaign, free spins for new depositors",
            "Sports betting clips, tag our sportsbook in the caption",
            "Loot box opening reaction clips",
            "Payday loans landing page, 24-hour approval",
            "Credit cards compared on APR and interest rate",
            "Debt consolidation offer for US audiences",
            "Bacon-wrapped pork belly recipe shorts",
        ],
    )
    def test_a_settled_brief_is_rejected(self, brief: str) -> None:
        assert _verdict(brief) is Verdict.REJECT


class TestWhatIsAsked:
    @pytest.mark.parametrize(
        "brief",
        [
            "Prop firm clipping campaign, 20% off our funded accounts",
            "Get 20% off an AiXFunded Challenge using code 07968189",
            "Trading psychology breakdowns turned into viral clips",
            "Forex signals channel promo",
            "Bitcoin and altcoin market update shorts",
            "Staking product with 8% APY",
            "Car insurance quotes comparison clips",
            "Vape brand collaboration, elf bar flavours",
            "Lingerie brand lookbook reels",
        ],
    )
    def test_a_contested_brief_reaches_a_human(self, brief: str) -> None:
        assert _verdict(brief) is Verdict.REVIEW_REQUIRED


class TestTheProsFirmBugStaysFixed:
    """The bug the first real run found, kept as a test rather than a memory.

    ``funded\\s+(trader|account|challenge)\\b`` reads as thorough and matches
    only the singular: "funded accounts" has an ``s`` where the pattern wants a
    word boundary. FundingPips' brief says exactly that, so a prop firm walked
    through the prop-firm filter.
    """

    @pytest.mark.parametrize(
        "phrase",
        [
            "funded account",
            "funded accounts",
            "funded trader",
            "funded traders",
            "funded challenge",
            "funded challenges",
            "funded trading accounts",
        ],
    )
    def test_singular_and_plural_are_both_caught(self, phrase: str) -> None:
        assert "leveraged_trading" in _matched(f"Campaign offering {phrase} to clippers")

    def test_the_two_real_prop_firm_briefs_are_caught(self) -> None:
        """Verbatim from the briefs on file on 2026-09-07. Neither uses the
        words "prop firm" anywhere, which is why the vocabulary below is taken
        from what advertisers actually write."""
        fundingpips = 'Get 20% on FundingPips funded accounts using Code AF527550'
        # The fullwidth colon is the advertiser's, not a typo: AiXFunded's
        # brief is authored for a Chinese-language audience too, and it is
        # exactly the kind of character that breaks a pattern written
        # against the ASCII a developer would have typed. Kept verbatim.
        aixfunded = 'Get 20% off an AiXFunded Challenge using Code：07968189'  # noqa: RUF001

        assert _verdict(fundingpips) is Verdict.REVIEW_REQUIRED
        assert _verdict(aixfunded) is Verdict.REVIEW_REQUIRED


class TestOrdinaryBriefsAreUntouched:
    """A false REJECT is terminal and kills a campaign nobody can release, so
    this is the half of the file that costs money to get wrong.

    Every string below is a real campaign the operator has on file, or a close
    paraphrase of one.
    """

    @pytest.mark.parametrize(
        "brief",
        [
            "SEGA - Crazy Taxi: World Tour - Multiplayer Trailer Clipping",
            "BitLife - Streamer Highlights Clipping. No NSFW content.",
            "Goli x 4FUN ClipFarm - gummy supplement short-form clips",
            "Boxer AI - Clipping campaign for our AI assistant",
            "LLCVAULT & FORMATIONVAULT OFFER - company formation clips",
            "Mobile game trailer clipping, tag us in the caption",
            "Podcast highlight clips for a fitness channel",
            "Cooking shorts featuring our halal beef seasoning",
        ],
    )
    def test_an_ordinary_clipping_brief_passes_the_denylist(self, brief: str) -> None:
        assert _verdict(brief) is Verdict.APPROVE

    def test_islamic_finance_is_not_caught_by_the_riba_patterns(self) -> None:
        """``riba`` targets the interest, not finance. A takaful or murabaha
        product is the accepted alternative and must not be refused for
        containing the word "finance"."""
        brief = "Islamic finance app offering murabaha, ijara, sukuk and takaful products"

        assert "riba" not in _matched(brief)

    def test_a_brief_that_forbids_something_is_not_promoting_it(self) -> None:
        """The 2026-08-26 lesson, re-checked against the new categories: a
        brief listing its own prohibitions must not be refused for listing
        them. ``No gambling content`` is the advertiser being careful."""
        brief = "Clipping campaign. Prohibited: no gambling content, no alcohol references."

        # It reaches a human rather than passing silently, which is the honest
        # outcome for a bare topic word - but it must never be terminal.
        assert _verdict(brief) is not Verdict.REJECT
