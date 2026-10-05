"""A ``BriefParser`` with no model behind it (SPEC 16.2).

Same port as :mod:`cros.campaign.parsing.llm_parser`, same refusal contract,
``model_id=None`` because there is no model to name. What it reads, it reads from
:mod:`cros.campaign.parsing.grammar` - quantities matched by shape rather than by
site vocabulary - and what it cannot read it says so about, loudly.

**Why this exists.** The hosted model costs $0.0449 a brief (measured
2026-10-05 over 48 calls) and the local alternative on this machine is
``llama3.1``, a class below the smallest model observed to hold the parser's
schema. Neither is a good answer for the fields that are not a judgement at all:
a rate, a currency, a view floor and a platform list are printed on the page in
a fixed syntax, and reading them is parsing, not reasoning.

**The three rules that make it safe to trust, in order of how much they cost to
get wrong.**

1. **A limit is never a rate.** ``earn up to $200 per 100k views`` is a ceiling
   and ``earn $50 per 100k views`` is a rate, one word apart, both on
   clipping.net. A ``CAP``-bound rate leaves ``rate`` empty, which leaves the
   payout unquantified, which parks the campaign. Reading it as a rate would
   price a campaign at four times what it pays - and the number would look
   perfectly reasonable on the card.

   It does not become ``per_creator_cap`` either, which is the subtler half and
   cost a measurement to find: that field is the most one creator can earn in
   total, and a ceiling on the *rate* is a different quantity the schema has no
   box for. So the ceiling stays unclaimed and reaches a person through rule 2.

2. **Every quantity is used or declared.** :func:`grammar.unclaimed_quantity_spans`
   enumerates money, views, followers, CPM and percentages independently of the
   extraction rules, and whatever no rule consumed goes into
   ``unparsed_clauses`` verbatim. A pattern set is always incomplete; this turns
   "incomplete" into "parked for a human" instead of "silently partial". It is
   the whole reason a deterministic parser can be allowed near a decision.

3. **The division happens here, once.** ``rate`` on the schema is per payout
   unit - per thousand views - and ``rate_basis_views`` is the provenance of
   what the page actually printed. ``$50 per 100k`` is stored as ``0.50`` with a
   basis of ``100000``. :class:`PayoutTerms` says why converting anywhere else
   divides twice.

**What it deliberately does not do.** No ethical verdict, no free-prose clause
mapping, no rights grant, no modification policy. Those are judgements, they need
a model, and a pattern that guessed at them would be inventing a constraint -
which the port forbids in the one sentence it spends on the subject.
"""

from __future__ import annotations

from decimal import Decimal

from cros.campaign.parsing import grammar
from cros.core.domain.rules_spec import (
    AudienceRequirements,
    PayoutModel,
    PayoutTerms,
    PlatformRate,
    PublicationRules,
    RulesSpec,
)
from cros.core.logging import get_logger
from cros.core.ports.brief_parser import ParseResult
from cros.core.ports.campaign_source import RawCampaign
from cros.core.ports.usage import ProviderCall, Usage
from cros.core.services.idempotency import content_hash

logger = get_logger(__name__)

PARSER_VERSION = "rules-1.0"

#: The payout unit everything converts to. Named rather than inlined because the
#: conversion appears twice - once per platform, once globally - and a literal
#: 1000 in two places is a literal that will disagree with itself eventually.
PAYOUT_UNIT_VIEWS = 1000


def _within(span: grammar.Match, start: int, end: int) -> bool:
    """Whether a span begins inside ``[start, end)``.

    A named function rather than a closure over the loop variables: a lambda
    capturing them binds late, which is correct only by accident here and stops
    being correct the moment the comprehension is deferred.
    """
    return start <= span.start < end


def _per_unit(amount: Decimal, basis_views: int) -> Decimal:
    """Convert a printed rate to per-thousand-views.

    Exact arithmetic on ``Decimal``, and no rounding: ``$50 per 100k`` is
    ``0.5`` and ``$1 per 1K`` is ``1``. Rounding here would be a silent haircut
    on the one number the economics are computed from.
    """
    return amount * Decimal(PAYOUT_UNIT_VIEWS) / Decimal(basis_views)


class RuleBriefParser:
    """Reads the quantitative half of a brief with patterns and no model."""

    def __init__(self, *, parser_version: str = PARSER_VERSION) -> None:
        self._parser_version = parser_version

    @property
    def parser_version(self) -> str:
        return self._parser_version

    def parse(self, campaign: RawCampaign) -> ProviderCall[ParseResult]:
        """Parse one brief.

        Never raises for an unreadable brief. There is no provider to be
        unavailable and no answer to fail validation - a brief this parser cannot
        read produces a spec with every quantity in ``unparsed_clauses``, which
        ``requires_human_review`` turns into REVIEW_REQUIRED. The two exception
        types in the port's contract belong to a model call and have no analogue
        here, which is itself the argument for this parser: its failure mode is a
        parked campaign rather than a refused one.
        """
        text = grammar.normalise(campaign.raw_brief)
        claimed: list[grammar.Match] = []

        payout, audience, publication = self._read(text, claimed)
        unread = grammar.unclaimed_quantity_spans(text, tuple(claimed))

        rules = RulesSpec(
            advertiser=campaign.advertiser,
            payout=payout,
            audience=audience,
            publication=publication,
            unparsed_clauses=unread,
            parser_warnings=self._warnings(payout, publication),
        )

        logger.info(
            "rule_parser.parsed",
            source=campaign.source,
            external_id=campaign.external_id,
            platform_rates=len(payout.platform_rates),
            quantified=payout.is_quantified,
            unparsed_clauses=len(unread),
            needs_review=rules.requires_human_review(),
        )

        return ProviderCall(
            result=ParseResult(
                rules=rules,
                parser_version=self._parser_version,
                model_id=None,
                content_hash=content_hash(campaign.raw_brief),
            ),
            # No provider was called, so there is nothing to bill. ``Usage.free``
            # exists for exactly this and still records *that* a call happened:
            # a zero-cost parse is not the same event as no parse, and the ledger
            # should be able to tell the two apart.
            usage=Usage.free("rule-parser"),
            raw={},
        )

    # --- Reading ------------------------------------------------------------

    def _read(
        self, text: str, claimed: list[grammar.Match]
    ) -> tuple[PayoutTerms, AudienceRequirements, PublicationRules]:
        platforms = grammar.find_platforms(text)
        platform_rates = self._platform_rates(text, claimed)

        rate: Decimal | None = None
        basis: int | None = None
        cap: Decimal | None = None
        minimum: Decimal | None = None

        # Global rate only when there is no per-platform table. With a table the
        # schema's own validator fills ``rate`` from the lowest of them, which is
        # the conservative reading and not this parser's business to second-guess.
        if not platform_rates:
            stated = [r for r in grammar.find_rates(text) if r.bound is grammar.Bound.EXACT]
            if stated:
                # **The lowest, not the first.** A clipping.net page states a
                # headline and then a bounty per artist - ``dj-snake $200/100k
                # whethan $100/100k`` - and document order would make the rate
                # depend on which artist the page happened to list first. The
                # lowest is the same rule ``PayoutTerms._rate_from_platforms``
                # already applies to a platform table, for the same reason: a
                # campaign that clears break-even at its worst rate clears it
                # everywhere, and the conservative reading cannot flatter a
                # campaign into being approved.
                best = min(stated, key=lambda r: _per_unit(r.amount, r.basis_views))
                rate = _per_unit(best.amount, best.basis_views)
                basis = best.basis_views
                claimed.append(best.span)

        # **A capped rate is not a per-creator cap, and this cost a measurement
        # to notice.** ``per_creator_cap`` is the most one creator can earn in
        # total; ``earn up to $40 per 100k views`` is a ceiling on the *rate*,
        # which the schema has no box for. Filling the total-earnings field with
        # a per-view ceiling agreed with the reference on 2 of 11 briefs - the
        # 9 were this confusion. So a ``CAP``-bound rate is left unclaimed on
        # purpose: it lands in ``unparsed_clauses`` and a person reads the page.
        for money in grammar.find_money(text):
            if platform_rates:
                break
            is_rate_ceiling = any(
                r.span.start <= money.span.start < r.span.end for r in grammar.find_rates(text)
            )
            if money.bound is grammar.Bound.CAP and cap is None and not is_rate_ceiling:
                cap = money.amount
                claimed.append(money.span)
            elif money.bound is grammar.Bound.FLOOR and minimum is None:
                minimum = money.amount
                claimed.append(money.span)

        currency = self._currency(text, platform_rates, rate)
        minimum_views = self._minimum_views(text, claimed)

        payout = PayoutTerms(
            model_type=(
                PayoutModel.PER_THOUSAND_VIEWS
                if (rate is not None or platform_rates)
                else PayoutModel.UNKNOWN
            ),
            currency=currency,
            rate=rate,
            rate_basis_views=basis,
            per_creator_cap=cap,
            minimum_payout=minimum,
            minimum_views=minimum_views,
            platform_rates=platform_rates,
        )
        return payout, AudienceRequirements(), PublicationRules(allowed_platforms=platforms)

    def _platform_rates(self, text: str, claimed: list[grammar.Match]) -> tuple[PlatformRate, ...]:
        """Read a per-platform rate table by segmenting on the platform names.

        contentrewards prints ``YouTube Per 1K views $1.00 Min payout $3.00 Max
        payout $300.00 Instagram Per 1K views ...``, so each platform owns the
        text between its own name and the next platform's. Segmenting is what
        keeps Instagram's minimum from being attributed to YouTube - and the
        shape generalises, because any layout that repeats a block per platform
        has that property whatever its wording.

        A platform named with no rate in its segment yields no entry. That is the
        ``Platforms:`` case on clipping.net, where the label is printed and the
        list behind it is empty: naming a platform is not stating what it pays.
        """
        marks = sorted(self._platform_positions(text), key=lambda p: p[0])
        if len(marks) < 2:
            return ()

        # **Matched on the whole text, then partitioned by segment - never matched
        # on the segment itself.** Matching per segment was the first version and
        # it broke rule 1 on live data: clipping.net writes ``earn up to $ 40 per
        # 100k views``, the modifier sits before the segment boundary, and a
        # window that starts at the boundary cannot see it. The cap was read as a
        # rate on 80 of 85 briefs. A span's meaning depends on text to its left,
        # so the left has to stay in scope.
        all_rates = grammar.find_rates(text)
        all_money = grammar.find_money(text)

        rates: list[PlatformRate] = []
        seen: set[str] = set()
        for index, (start, name) in enumerate(marks):
            end = marks[index + 1][0] if index + 1 < len(marks) else len(text)
            found = [
                r
                for r in all_rates
                if _within(r.span, start, end) and r.bound is grammar.Bound.EXACT
            ]
            if not found or name in seen:
                continue
            first = found[0]
            floors = [
                m
                for m in all_money
                if _within(m.span, start, end) and m.bound is grammar.Bound.FLOOR
            ]
            caps = [
                m for m in all_money if _within(m.span, start, end) and m.bound is grammar.Bound.CAP
            ]
            rates.append(
                PlatformRate(
                    platform=name,
                    rate=_per_unit(first.amount, first.basis_views),
                    rate_basis_views=first.basis_views,
                    minimum_payout=floors[0].amount if floors else None,
                    per_creator_cap=caps[0].amount if caps else None,
                )
            )
            seen.add(name)
            claimed.append(first.span)
            for money in floors[:1] + caps[:1]:
                claimed.append(money.span)
        return tuple(rates)

    def _platform_positions(self, text: str) -> list[tuple[int, str]]:
        """Where each platform name occurs, for segmenting.

        Only the *first* occurrence of each platform is a segment boundary. A
        brief that mentions TikTok in its prose and again in its rate table would
        otherwise cut the table in half at the prose mention.
        """
        import re

        positions: list[tuple[int, str]] = []
        for pattern, canonical in grammar._PLATFORMS:
            match = re.search(pattern, text, re.IGNORECASE)
            if match and all(name != canonical for _, name in positions):
                positions.append((match.start(), canonical))
        return positions

    def _currency(
        self, text: str, platform_rates: tuple[PlatformRate, ...], rate: Decimal | None
    ) -> str:
        """The currency the brief states, with the payment method as a tiebreak.

        ``Payment usdt`` beside ``$`` figures is a real brief on file, and the
        2026-10-04 measurement caught a local model answering ``USD`` for it. The
        stablecoin wins here: a dollar sign is how the amount is written, and the
        payment line is what the advertiser pays in.
        """
        methods = grammar.find_payment_methods(text)
        for method in methods:
            if method in {"usdt", "usdc"}:
                return method.upper()
        monies = grammar.find_money(text)
        for money in monies:
            if money.currency not in {"USD"}:
                return money.currency
        return "USD"

    def _minimum_views(self, text: str, claimed: list[grammar.Match]) -> int | None:
        """The view floor, when the text pins one down.

        Takes a ``FLOOR``-bound count only. ``Min Views 50,000`` qualifies;
        ``100k views`` in a rate expression does not, and neither does a bare
        audience figure in prose - an unqualified number next to the word
        ``views`` is as likely to be a boast about reach as a threshold.
        """
        for count in grammar.find_view_counts(text):
            if count.bound is grammar.Bound.FLOOR:
                claimed.append(count.span)
                return count.views
        return None

    def _warnings(self, payout: PayoutTerms, publication: PublicationRules) -> tuple[str, ...]:
        """What the parser is unsure of, in sentences an operator can act on.

        A warning is not a blocker - ``unparsed_clauses`` does that - so these say
        what was *read* in a way that could be wrong, rather than what was
        missed.
        """
        warnings: list[str] = []
        if payout.per_creator_cap is not None and payout.rate is None:
            warnings.append(
                "The brief states a maximum payout but no rate, so what it pays per view "
                "is unknown; the maximum is not a rate and has not been used as one."
            )
        if not publication.allowed_platforms:
            warnings.append(
                "No platform is named anywhere in this brief. An empty platform list reads "
                "as 'no restriction' downstream, so treat it as unstated rather than open."
            )
        if payout.platform_rates and len(payout.platform_rates) < len(
            publication.allowed_platforms
        ):
            warnings.append(
                f"{len(publication.allowed_platforms)} platform(s) are named but only "
                f"{len(payout.platform_rates)} state a rate."
            )
        return tuple(warnings)
