"""Pricing a payout ladder (SPEC 18, closing the last unmodellable payout model).

``PayoutTerms`` carried one rate, so a brief paying on a ladder - "$0.50 per
thousand up to 100k, $1.50 after that" - could not be represented at all. The
engine refused to score it rather than pricing it as if it were flat, which was
the right refusal and a permanent one: every tiered campaign went to a human who
had to do the arithmetic by hand.

**The distinction the whole module exists for.** Two briefs can state the same
ladder and mean different things by it:

    MARGINAL       views inside each band earn that band's rate, the way income
                   tax works. 150k views at "0.50 to 100k, then 1.50" earns
                   100 x 0.50 + 50 x 1.50 = 125.
    WHOLE_AMOUNT   the band reached sets the rate for *every* view. The same
                   150k views earn 150 x 1.50 = 225.

That is an 80% difference on the same sentence, so guessing which one a brief
means is not a rounding error - it is the whole answer. A brief that does not
say carries ``TierBasis.UNKNOWN`` and the engine refuses, exactly as it refuses
an unquantified rate. What it no longer does is refuse the briefs that *are*
clear.

Rates are per thousand views, matching ``PER_THOUSAND_VIEWS``. Views below the
first band's threshold earn nothing: a ladder starting at 10k is a brief saying
the first ten thousand views are unpaid.
"""

from __future__ import annotations

import math
from decimal import Decimal

from cros.core.domain.rules_spec import PayoutTier, TierBasis

#: Views one unit of a per-thousand rate buys. The engine's own constant, kept
#: here rather than imported to avoid a cycle: the engine imports this module.
VIEWS_PER_UNIT = Decimal("1000")


def revenue_at(tiers: tuple[PayoutTier, ...], basis: TierBasis, views: int) -> Decimal:
    """What ``views`` views earn under this ladder.

    Zero below the first threshold, and zero for an empty ladder - an absent
    ladder pays nothing rather than raising, so a caller that forgot to check
    gets an obviously wrong answer rather than a plausible one.
    """
    if not tiers or views <= 0:
        return Decimal("0")

    if basis is TierBasis.WHOLE_AMOUNT:
        rate = _rate_reached(tiers, views)
        return _per_unit(Decimal(views) * rate)

    total = Decimal("0")
    for index, tier in enumerate(tiers):
        if views <= tier.min_views:
            break
        upper = tiers[index + 1].min_views if index + 1 < len(tiers) else views
        band = min(views, upper) - tier.min_views
        if band > 0:
            total += Decimal(band) * tier.rate
    return _per_unit(total)


def break_even_views(
    tiers: tuple[PayoutTier, ...], basis: TierBasis, cost: Decimal
) -> int | None:
    """Fewest views at which the ladder covers ``cost``.

    ``None`` when no number of views ever does - every band paying zero, or an
    empty ladder. That is a refusal for the caller to report, not a zero: "no
    views are needed" and "no number of views suffices" are opposite claims.

    A non-positive cost breaks even at zero views, which is the honest answer
    for work that costs nothing rather than a special case worth refusing.
    """
    if cost <= 0:
        return 0
    if not tiers:
        return None

    if basis is TierBasis.WHOLE_AMOUNT:
        return _break_even_whole(tiers, cost)
    return _break_even_marginal(tiers, cost)


def _break_even_marginal(tiers: tuple[PayoutTier, ...], cost: Decimal) -> int | None:
    """Walk the bands, spending the cost down as each one is crossed."""
    for index, tier in enumerate(tiers):
        earned = revenue_at(tiers, TierBasis.MARGINAL, tier.min_views)
        remaining = cost - earned
        if remaining <= 0:
            # A lower band already covered it; the exact point is inside that
            # band and was returned on an earlier pass.
            return tier.min_views
        if tier.rate <= 0:
            continue

        needed = math.ceil(remaining * VIEWS_PER_UNIT / tier.rate)
        candidate = tier.min_views + needed
        is_last = index + 1 == len(tiers)
        if is_last or candidate <= tiers[index + 1].min_views:
            return candidate

    return None


def _break_even_whole(tiers: tuple[PayoutTier, ...], cost: Decimal) -> int | None:
    """The lowest view count in any band whose own rate covers the cost there.

    Every band is tried rather than only the one the answer "should" fall in,
    because a ladder is not required to have rising rates - a brief may pay less
    at the top, and refusing to notice would report a break-even the brief does
    not offer.
    """
    best: int | None = None
    for index, tier in enumerate(tiers):
        if tier.rate <= 0:
            continue
        needed = math.ceil(cost * VIEWS_PER_UNIT / tier.rate)
        candidate = max(needed, tier.min_views)
        is_last = index + 1 == len(tiers)
        if not is_last and candidate >= tiers[index + 1].min_views:
            # Reaching that many views moves the clip into the next band, where
            # this band's rate no longer applies. Not an answer.
            continue
        if best is None or candidate < best:
            best = candidate
    return best


def effective_rate(
    tiers: tuple[PayoutTier, ...], basis: TierBasis, views: int
) -> Decimal | None:
    """The per-thousand rate this ladder actually pays *by* ``views``.

    The blended figure, not the band's own rate: under a marginal ladder the
    rate at the margin is not what the clip has earned on average, and a card
    showing the top band's rate beside a total computed from all of them would
    invite the reader to multiply two numbers that do not go together.
    """
    if views <= 0:
        return None
    revenue = revenue_at(tiers, basis, views)
    if revenue <= 0:
        return Decimal("0")
    return revenue * VIEWS_PER_UNIT / Decimal(views)


def describe(tiers: tuple[PayoutTier, ...], basis: TierBasis) -> str:
    """The ladder in one line, for an audit event and a card."""
    if not tiers:
        return "no tiers stated"
    bands = ", ".join(f"from {tier.min_views}: {tier.rate}" for tier in tiers)
    return f"{bands} (per {int(VIEWS_PER_UNIT)} views, {basis.value})"


def _rate_reached(tiers: tuple[PayoutTier, ...], views: int) -> Decimal:
    """The rate of the highest band this view count has reached."""
    rate = Decimal("0")
    for tier in tiers:
        if views >= tier.min_views:
            rate = tier.rate
        else:
            break
    return rate


def _per_unit(value: Decimal) -> Decimal:
    """``value`` is a count of views times a per-thousand rate; scale it to money.

    Exact throughout: ``Decimal`` division, never a float, because these figures
    are compared against a cost table that is exact and a cent of drift in a
    break-even is a cent of drift in a decision.
    """
    return value / VIEWS_PER_UNIT if value else Decimal("0")
