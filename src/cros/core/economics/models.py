"""Economic value objects (SPEC 18, SPEC 46).

The shape mirrors ``core/risk/models.py`` - a verdict, the factors that produced
it, and the confidence the whole thing carries - because they answer the same
kind of question under the same constraint: state what is known, name what is
not, and never let the second look like the first.

What is different here is that the arithmetic *is* the product. Risk is ordinal
because a probability would be invented; cost and break-even are exact, because
they are division on a price table and a rate. So this module carries real
numbers - and carries them as ``Decimal`` and ``int``, never ``float``, so that
nothing rounded can be mistaken for something measured.

**The one number that is not here is a views forecast.** ``break_even_views`` is
the number of views at which a clip stops losing money. It is not a prediction
that the clip will reach it, and ``explain()`` says so in every line it
produces, because that is the single misreading that would turn this engine into
a liar.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from cros.core.domain.enums import (
    ConfidenceLevel,
    ContentType,
    SaturationLevel,
    ScoreVerdict,
)
from cros.core.domain.rules_spec import PayoutModel
from cros.core.ports.usage import DISPLAY_QUANT, Money


class ScoreImpact(StrEnum):
    """What one factor does to the verdict.

    The split encodes the rule that keeps ``ABANDONED`` honest: **a policy
    number can be moved, a brief cannot.** A conclusion resting on a ceiling in
    ``economic_policy.yaml`` is a ``REFUSAL`` and goes to a human, because the
    operator can change the ceiling and might want to. Only arithmetic on the
    brief itself - a rate below cost, a per-creator cap that cannot pay for one
    clip, a deadline already past - is a ``REJECTION`` and reaches a terminal
    state.
    """

    #: Reported, changes nothing. The disclosures are most of the value of a
    #: score: they are what an operator overrules a verdict on.
    DISCLOSURE = "DISCLOSURE"
    #: CROS will not decide this alone -> ``UNSCOREABLE``.
    REFUSAL = "REFUSAL"
    #: The arithmetic is certain and negative -> ``NOT_WORTHWHILE``.
    REJECTION = "REJECTION"


@dataclass(frozen=True, slots=True)
class ScoreFactor:
    """One reason the score is what it is."""

    code: str
    label: str
    impact: ScoreImpact
    detail: str

    def payload(self) -> dict[str, str]:
        return {
            "code": self.code,
            "label": self.label,
            "impact": self.impact.value,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class CampaignScore:
    """One campaign, priced as one content type, at one moment.

    Every monetary field is ``Money`` and every view count is ``int``. A field
    that is ``None`` means the value could not be derived from what was known -
    it never means zero. That distinction is the whole point of the type:
    ``capacity_posts = 0`` says "no clips can be made today", while
    ``capacity_posts = None`` says "the brief never said how often we may post".
    """

    verdict: ScoreVerdict
    content_type: ContentType
    payout_model: PayoutModel
    #: The policy currency. Every amount on the score is in it, and a brief that
    #: pays in another one is refused rather than converted.
    currency: str
    #: ``None`` when the content type has no recipe: unpriceable, not free.
    cost_per_clip: Money | None
    #: What one payout unit pays - per post, per accepted submission, or per
    #: thousand views, depending on ``payout_model``.
    revenue_per_unit: Money | None
    #: Known only for the models that pay per post. View-denominated campaigns
    #: have no margin until a view count exists.
    margin_per_unit: Money | None
    #: Views at which revenue covers cost. **Not a forecast.**
    break_even_views: int | None
    #: The view floor the brief itself imposes, whichever of ``minimum_views``
    #: and the total implied by ``minimum_payout`` binds harder.
    brief_minimum_views: int | None
    #: Clips that can actually be produced and posted. ``None`` when the posting
    #: rate is unstated - an unstated cap is not a licence to assume infinity.
    capacity_posts: int | None
    saturation: SaturationLevel
    confidence: ConfidenceLevel
    #: Always reported beside the confidence: "LOW confidence" from two
    #: observations and from four are different statements (V7 correction #2).
    observation_count: int
    #: Present only when observations exist. With none, the payload says the
    #: upside is unmeasured rather than printing an invented figure.
    expected_value: Money | None
    factors: tuple[ScoreFactor, ...]
    #: The ``version_tag`` of the policy this was scored under, so a past
    #: decision stays explainable after the price table changes.
    policy_version: str
    scored_at: datetime

    # --- Queries ------------------------------------------------------------

    @property
    def required_views(self) -> int | None:
        """Views a clip must reach before it is worth having made.

        The harder of the two floors: covering cost, and clearing whatever
        threshold the brief sets before it pays anything at all.
        """
        floors = [v for v in (self.break_even_views, self.brief_minimum_views) if v is not None]
        return max(floors) if floors else None

    @property
    def binding_floor(self) -> str | None:
        """Which of the two floors dominates. ``None`` when neither is known."""
        if self.break_even_views is None and self.brief_minimum_views is None:
            return None
        if self.brief_minimum_views is None:
            return "break_even"
        if self.break_even_views is None:
            return "brief_minimum"
        if self.brief_minimum_views > self.break_even_views:
            return "brief_minimum"
        return "break_even"

    @property
    def is_recommended(self) -> bool:
        return self.verdict is ScoreVerdict.VIABLE

    def factors_with(self, impact: ScoreImpact) -> tuple[ScoreFactor, ...]:
        return tuple(f for f in self.factors if f.impact is impact)

    @property
    def deciding_factors(self) -> tuple[ScoreFactor, ...]:
        """The factors that produced the verdict, ignoring the disclosures."""
        if self.verdict is ScoreVerdict.NOT_WORTHWHILE:
            return self.factors_with(ScoreImpact.REJECTION)
        if self.verdict is ScoreVerdict.UNSCOREABLE:
            return self.factors_with(ScoreImpact.REFUSAL)
        return ()

    # --- Rendering ----------------------------------------------------------

    def payload(self) -> dict[str, Any]:
        """Shape written to the ``CAMPAIGN_SCORED`` audit event.

        Free of floats by construction: money is rendered as the string form of
        an exact ``Decimal``, and every count is an ``int``. A float in this
        payload would be a number that cannot be reproduced from the inputs,
        which is the one thing a decision record may not contain.
        """
        return {
            "verdict": self.verdict.value,
            "content_type": self.content_type.value,
            "payout_model": self.payout_model.value,
            "policy_version": self.policy_version,
            "cost_per_clip": _money(self.cost_per_clip),
            "currency": self.currency,
            "revenue_per_unit": _money(self.revenue_per_unit),
            "margin_per_unit": _money(self.margin_per_unit),
            "break_even_views": self.break_even_views,
            "brief_minimum_views": self.brief_minimum_views,
            "required_views": self.required_views,
            "binding_floor": self.binding_floor,
            "capacity_posts": self.capacity_posts,
            "saturation": self.saturation.value,
            "confidence": self.confidence.value,
            "observation_count": self.observation_count,
            # Spelled out rather than omitted. A missing key reads as an
            # oversight; "UNKNOWN" is a statement.
            "expected_value": _money(self.expected_value) or "UNKNOWN",
            "scored_at": self.scored_at.isoformat(),
            "factors": [f.payload() for f in self.factors],
        }

    def explain(self) -> str:
        """One line an operator can read at 2am.

        Always names break-even as break-even. An operator who reads "210 views
        to break even" as "this will get 210 views" has been misled by the tool,
        not by their own optimism.
        """
        cost = _amount(self.cost_per_clip) if self.cost_per_clip else "unpriceable"
        head = f"{self.verdict.value} as {self.content_type.value} at {cost}/clip"

        if self.verdict is not ScoreVerdict.VIABLE:
            reasons = "; ".join(f.label for f in self.deciding_factors) or "no factors recorded"
            return f"{head}: {reasons}."

        parts: list[str] = []
        if self.margin_per_unit is not None:
            parts.append(f"margin {_amount(self.margin_per_unit)} per unit")
        if self.required_views is not None:
            floor = "the brief's own minimum" if self.binding_floor == "brief_minimum" else None
            views = f"needs {self.required_views} views to break even (a threshold, not a forecast)"
            parts.append(f"{views}, set by {floor}" if floor else views)
        parts.append(
            "capacity unknown" if self.capacity_posts is None else f"{self.capacity_posts} clips"
        )
        parts.append(f"saturation {self.saturation.value}")
        parts.append(f"{self.confidence.value} confidence from {self.observation_count} posts")
        return f"{head}: {', '.join(parts)}."


def _money(value: Money | None) -> str | None:
    """Exact string form, or ``None``. Never a float, never a rounded display."""
    return None if value is None else str(value.amount)


def _amount(value: Money) -> str:
    """Money for a human, without rounding away what matters.

    ``Money.display()`` quantises to two decimals, which is right for a payout
    and wrong for a clip: most recipes cost a fraction of a cent, so every one
    of them would render as ``0.01 USD`` and the difference between production
    types - the entire question the engine answers - would be invisible.

    So: two decimals when two decimals are exact, and the full figure otherwise.
    """
    amount = value.amount.normalize()
    display = amount.quantize(DISPLAY_QUANT)
    if display == amount:
        amount = display
    return f"{amount:f} {value.currency}"
