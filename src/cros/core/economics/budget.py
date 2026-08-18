"""The spending ceilings, enforced before the money is spent (SPEC 34).

``economic_policy.yaml`` has carried two hard ceilings since M2, and until now
only one half of the system respected them. Scoring *predicts* a breach:
``_cost_ceilings`` refuses to recommend a campaign whose recipe costs more than
``max_cost_per_clip``. The render path *spends*, and it checked nothing - so a
clip could be driven by hand past a ceiling scoring had already refused, and the
first record of it was a ``costs`` row written after the encode.

This is the missing half. Same two ceilings, same policy file, asked before the
renderer is called rather than after.

**It is a backstop, not a live guard, and saying so matters.** The shipped
recipes cost 0.0115-0.0135 per clip against a 0.50 ceiling, and local FFmpeg
records its compute at zero - so on today's configuration nothing here can fire.
It becomes load-bearing the moment a paid renderer is wired, which is exactly
when nobody will remember to add it. An unbounded loop over an asset's moments
is still an unbounded loop.

**Why an unpriceable clip is refused rather than waved through.** A content type
with no recipe cannot be checked against a ceiling. "Cannot be priced" is not
"costs nothing" - it is the one case where proceeding means encoding with no
idea what it costs, which is the thing the ceilings exist to prevent.
"""

from __future__ import annotations

from dataclasses import dataclass

from cros.core.ports.usage import Money


@dataclass(frozen=True, slots=True)
class BudgetVerdict:
    """Whether this render may proceed, and the operator's next move if not.

    ``code`` is stable and machine-readable; ``reason`` is the sentence written
    to the clip row and read at 2am. A refusal always names both the amount and
    the ceiling it broke, because "over budget" without the two numbers is a
    refusal nobody can act on.
    """

    allowed: bool
    code: str | None = None
    reason: str = ""

    @staticmethod
    def allow() -> BudgetVerdict:
        return BudgetVerdict(allowed=True)


def check_render_budget(
    *,
    estimated: Money | None,
    per_clip_ceiling: Money,
    remaining_today: Money,
) -> BudgetVerdict:
    """May this clip be encoded, given what it will cost and what is left today?

    Asked in the order the refusals matter. An unpriceable clip fails first
    because the other two questions cannot be asked about it at all. The
    per-clip ceiling comes next: it is a property of this clip alone and does
    not change by waiting, so it is the refusal the operator must act on rather
    than sit out. The daily budget comes last, because it is the only one of the
    three that tomorrow fixes on its own.

    Args:
        estimated: what the price table says one clip of this type costs, or
            ``None`` when the type has no recipe.
        per_clip_ceiling: ``budgets.max_cost_per_clip``.
        remaining_today: today's infrastructure ceiling minus today's spend.
            May be negative - "we are already over" is a different fact from
            "there is nothing left", and both refuse here.
    """
    if estimated is None:
        return BudgetVerdict(
            allowed=False,
            code="render_cost_unpriceable",
            reason=(
                "This clip's content type has no recipe in the price table, so what "
                "encoding it would cost is unknown. An unpriced type is one CROS "
                "cannot cost, not one that costs nothing. Add a recipe to "
                "economic_policy.yaml and re-drive this clip."
            ),
        )

    if per_clip_ceiling < estimated:
        return BudgetVerdict(
            allowed=False,
            code="render_cost_ceiling_exceeded",
            reason=(
                f"One clip is priced at {estimated.display()} against a per-clip "
                f"ceiling of {per_clip_ceiling.display()}, so it was not encoded. "
                "Either the ceiling is too low for this kind of production or the "
                "recipe is too expensive; both are the operator's call, and neither "
                "is fixed by waiting."
            ),
        )

    if remaining_today < estimated:
        return BudgetVerdict(
            allowed=False,
            code="daily_budget_exhausted",
            reason=(
                f"One clip is priced at {estimated.display()} and today has "
                f"{remaining_today.display()} left of its infrastructure budget, so "
                "it was not encoded. The clip is unchanged and re-driving it "
                "tomorrow, or raising the daily ceiling, are both routes through."
            ),
        )

    return BudgetVerdict.allow()
