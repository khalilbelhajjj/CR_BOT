"""RulesSpec - the machine-readable form of a campaign brief (SPEC 16.2).

A brief is prose written by an advertiser. A ``RulesSpec`` is what the rest of
CROS is allowed to reason about: eligibility, content constraints, payout terms
and publication rules, all typed.

Design rule that runs through this whole model: **absence is not permission.**
Every optional field means "the brief did not say", never "anything goes". A
constraint the parser could not extract is recorded in ``unparsed_clauses`` and
raises the campaign's uncertainty, which the gates read as a reason to ask a
human rather than to proceed (SPEC 5.3, SPEC 49).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from cros.core.domain.enums import ContentType


class PayoutModel(StrEnum):
    PER_THOUSAND_VIEWS = "PER_THOUSAND_VIEWS"
    FLAT_PER_POST = "FLAT_PER_POST"
    PER_ACCEPTED_SUBMISSION = "PER_ACCEPTED_SUBMISSION"
    TIERED = "TIERED"
    UNKNOWN = "UNKNOWN"


#: What the figure beside a rate is *per*, in the words a person would use.
#:
#: **One mapping because there were two, and one of them was no mapping at all.**
#: The board's rate cell printed ``payout_model.lower()`` and the campaign card
#: printed ``payout_model.value.lower()``, so both put "per_thousand_views" - a
#: constant's name - on the surface where the operator decides, and on
#: clipping campaigns that is every card. Fixed on the board first, on
#: 2026-09-25, which left the phone and the board disagreeing about the same
#: figure; this is the fix in the one place they can both read.
_PAYOUT_UNIT_PHRASES: Final[Mapping[str, str]] = {
    PayoutModel.PER_THOUSAND_VIEWS: "per 1k views",
    PayoutModel.FLAT_PER_POST: "per post",
    PayoutModel.PER_ACCEPTED_SUBMISSION: "per accepted clip",
    PayoutModel.TIERED: "tiered",
    PayoutModel.UNKNOWN: "unit not stated",
}


def payout_unit_phrase(model: PayoutModel | str) -> str:
    """What a rate under ``model`` is paid per, for a person to read.

    Takes a string as well as the enum because the board carries the model as
    one - ``BoardRow`` is flat values, deliberately - and a caller holding
    ``"PER_THOUSAND_VIEWS"`` is asking the identical question.

    A model nobody has written a phrase for falls back to its own name with the
    underscores taken out. That reads awkwardly, which is the point: a unit this
    function does not know should look unfinished rather than silently borrow
    the meaning of one it does.
    """
    key = str(model).upper()
    return _PAYOUT_UNIT_PHRASES.get(key, key.lower().replace("_", " "))


class TierBasis(StrEnum):
    """How a payout ladder pays out - the one thing a tiered brief must say.

    Two briefs can state the same ladder and mean different things by it, and
    the difference is not a rounding error. "0.50 per thousand to 100k, then
    1.50" pays 125 for 150k views read one way and 225 read the other.

    So there is no default worth having. A brief that does not make it explicit
    is ``UNKNOWN``, which is unquantified, which sends the campaign to a human -
    the same answer CROS gives to a brief that states no rate at all.
    """

    #: Views inside each band earn that band's rate, the way income tax works.
    MARGINAL = "MARGINAL"
    #: The highest band reached sets the rate for *every* view, not only the
    #: ones above its threshold.
    WHOLE_AMOUNT = "WHOLE_AMOUNT"
    UNKNOWN = "UNKNOWN"


class PayoutTier(BaseModel):
    """One band of a ladder: a threshold, and the rate that applies from it.

    ``min_views`` is where the band starts, so a ladder whose first band starts
    above zero is a brief stating that the views below it are unpaid - which is
    a floor, and is folded into the qualifying-views floor the engine reports.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    min_views: Annotated[int, Field(ge=0)]
    rate: Annotated[Decimal, Field(ge=0, description="Amount per thousand views in this band.")]


class ModificationPolicy(StrEnum):
    """What the brief allows to be done to the source material."""

    NO_MODIFICATION = "NO_MODIFICATION"
    EDITING_ALLOWED = "EDITING_ALLOWED"
    EDITING_REQUIRED = "EDITING_REQUIRED"
    UNKNOWN = "UNKNOWN"


class RightsGrant(BaseModel):
    """Evidence that the advertiser grants the right to use the material.

    V7 correction #3. A brief saying "clip our podcast" is an instruction, not
    a licence. Before any TYPE A or TYPE D publication, CROS requires a
    quotable clause and a link to where it was found. Absent that, the
    LegalGate blocks - a copyright strike removes an account permanently, which
    outranks any EV the campaign carries (SPEC 56).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    clause_text: str = Field(min_length=1)
    source_url: str | None = None
    evidence_key: str | None = Field(
        default=None, description="Storage key of a screenshot of the clause."
    )
    covers_content_types: tuple[ContentType, ...] = ()
    notes: str | None = None


class PlatformRate(BaseModel):
    """What one campaign pays on one platform.

    **The shape real clipping campaigns actually have, and the one CROS could
    not hold.** A brief says TikTok $1.75 per thousand, Instagram $1.50,
    YouTube $1.75, each with its own minimum - three numbers where
    :class:`PayoutTerms` had one field. The parser did the only honest thing
    available to it: it left ``rate`` empty and copied the three lines into
    ``unparsed_clauses``, which made the payout unquantified, which parked the
    campaign for a human. Every multi-platform campaign, every time, and they
    are the normal kind.

    So the terms were never wrong and the parser was never wrong. The schema
    had no box, and the missing box read as a missing number.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    #: ``tiktok``, ``instagram``, ``youtube`` - the vocabulary in
    #: ``accounts.platform``. Normalised on the way in, because a brief writes
    #: "IG Reels" and an account row says "instagram".
    platform: str = Field(min_length=1)
    rate: Annotated[Decimal, Field(ge=0, description="Amount per payout unit on this platform.")]
    #: The view count this platform's rate was printed against. Provenance on
    #: the same terms as :attr:`PayoutTerms.rate_basis_views` - ``rate`` above is
    #: already per payout unit, and the division happened at the parser.
    rate_basis_views: int | None = Field(default=None, gt=0)
    minimum_payout: Decimal | None = None
    per_creator_cap: Decimal | None = None
    minimum_views: int | None = None

    @field_validator("platform", mode="before")
    @classmethod
    def _canonical(cls, value: object) -> object:
        """ "YouTube Shorts" and "youtube" are the same platform.

        Done here rather than at each reader for the reason
        :mod:`cros.core.domain.platforms` exists at all: comparing a brief's
        surface form against an account's value with ``in`` produced two wrong
        answers at once the first time a real brief reached a gate.
        """
        from cros.core.domain.platforms import canonical_platform

        return canonical_platform(str(value)) if isinstance(value, str) else value


class PayoutTerms(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    model_type: PayoutModel = PayoutModel.UNKNOWN
    currency: str = "USD"
    rate: Decimal | None = Field(default=None, description="Amount per payout unit.")
    #: The view count the brief quoted ``rate`` against, exactly as printed:
    #: 1000 for "$2 per 1,000 views", 100000 for "$80 per 100k views".
    #:
    #: **Provenance, not arithmetic.** ``rate`` is always per payout unit - per
    #: thousand views, for ``PER_THOUSAND_VIEWS`` - by the time it reaches this
    #: model; the division happens once, at the parser boundary, and never here.
    #: Converting in a validator would divide a second time every time a stored
    #: spec was loaded back, which is a worse bug than the one this field exists
    #: to fix.
    #:
    #: Kept because a figure nobody can trace back to the words on the page is
    #: a figure an operator has to re-read the brief to check. ``None`` where
    #: the brief states no single rate - including when ``rate`` was filled from
    #: ``platform_rates``, each of which carries its own unit and converts on
    #: the same path - and on every spec parsed before 2026-09-25.
    rate_basis_views: int | None = Field(
        default=None,
        gt=0,
        description="Views the rate was printed against, e.g. 1000 or 100000.",
    )
    #: Total budget across all creators; drives saturation (SPEC 18).
    pool_total: Decimal | None = None
    #: Maximum any single creator can earn.
    per_creator_cap: Decimal | None = None
    minimum_payout: Decimal | None = None
    #: Views below this threshold earn nothing.
    minimum_views: int | None = None
    payment_delay_days: int | None = None
    #: The ladder, for ``TIERED``. Ascending by ``min_views``; empty for every
    #: other payout model, where a ladder would be a contradiction rather than
    #: extra information.
    tiers: tuple[PayoutTier, ...] = ()
    #: Which reading of the ladder the brief states. See :class:`TierBasis` -
    #: there is deliberately no usable default.
    tier_basis: TierBasis = TierBasis.UNKNOWN
    #: One entry per platform when the brief pays differently on each, which is
    #: the normal shape of a clipping campaign. Empty when it states one rate.
    platform_rates: tuple[PlatformRate, ...] = ()

    @model_validator(mode="before")
    @classmethod
    def _rate_from_platforms(cls, data: object) -> object:
        """Fill ``rate`` from the platform rates when the brief gave no single one.

        **The lowest of them, deliberately.** A campaign that clears break-even
        at its worst platform clears it everywhere, so the conservative reading
        is the one that cannot flatter a campaign into being cut - the same rule
        ``hardest_floor`` follows for view thresholds. Taking the highest would
        price every multi-platform campaign off the platform CROS might not even
        publish to.

        Filling the field rather than teaching the economic engine about
        platforms is the point of doing it here: every existing call site reads
        ``payout.rate`` and keeps working unchanged, and the per-platform detail
        stays on the spec for a card to show and for allocation to use later.
        The minimums move together with the rate for the same reason - a
        threshold from one platform beside a rate from another would be a
        campaign nobody could reproduce from the brief.
        """
        if not isinstance(data, dict):
            return data
        rates = data.get("platform_rates")
        if data.get("rate") is not None or not rates:
            return data

        try:
            parsed = [r if isinstance(r, PlatformRate) else PlatformRate(**r) for r in rates]
        except (TypeError, ValueError):
            # Malformed entries are left for pydantic to refuse below with a
            # message about the field the operator can actually see.
            return data
        if not parsed:
            return data

        worst = min(parsed, key=lambda r: r.rate)
        filled = dict(data)
        filled["rate"] = worst.rate
        for name in ("minimum_payout", "per_creator_cap", "minimum_views"):
            if filled.get(name) is None:
                filled[name] = getattr(worst, name)
        return filled

    def rate_on(self, platform: str) -> Decimal | None:
        """What this campaign pays on one platform, when it says.

        Falls back to the flat ``rate``, which after the validator above is the
        worst platform's - so a caller that asks about a platform the brief
        never mentioned gets the conservative answer rather than nothing.
        """
        from cros.core.domain.platforms import canonical_platform

        wanted = canonical_platform(platform)
        for entry in self.platform_rates:
            if entry.platform == wanted:
                return entry.rate
        return self.rate

    @model_validator(mode="after")
    def _check_tiers(self) -> PayoutTerms:
        """A ladder has to be a ladder: ascending, and only where it belongs.

        Both refusals are about reading the brief back later. Unsorted bands
        would make ``revenue_at`` walk them in the wrong order and return a
        number nobody could reproduce from the brief; a ladder on a flat payout
        model is two contradictory statements of what the campaign pays, and
        picking one of them silently is the kind of guess this project refuses.
        """
        if not self.tiers:
            return self

        if self.model_type is not PayoutModel.TIERED:
            raise ValueError(
                f"tiers are only meaningful for TIERED payouts, not {self.model_type.value}"
            )

        thresholds = [tier.min_views for tier in self.tiers]
        if thresholds != sorted(thresholds) or len(set(thresholds)) != len(thresholds):
            raise ValueError(
                f"payout tiers must be strictly ascending by min_views, got {thresholds}"
            )
        return self

    @property
    def is_quantified(self) -> bool:
        """True when EV can be computed at all.

        The EconomicEngine refuses to score an unquantified campaign rather
        than substituting a guessed rate (SPEC 46).
        """
        if self.model_type is PayoutModel.UNKNOWN:
            return False
        if self.model_type is PayoutModel.TIERED:
            # A ladder needs its bands *and* the reading of them. Either one
            # missing leaves a figure that cannot be computed rather than one
            # that can be computed roughly, which is the same situation a
            # missing rate puts every other model in.
            return bool(self.tiers) and self.tier_basis is not TierBasis.UNKNOWN
        return self.rate is not None


class ContentConstraints(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    min_duration_s: Annotated[int, Field(ge=0)] | None = None
    max_duration_s: Annotated[int, Field(ge=0)] | None = None
    allowed_aspect_ratios: tuple[str, ...] = ()
    required_hashtags: tuple[str, ...] = ()
    forbidden_hashtags: tuple[str, ...] = ()
    required_mentions: tuple[str, ...] = ()
    required_cta: str | None = None
    required_disclosure: str | None = Field(
        default=None, description="e.g. a paid-partnership disclosure the brief mandates."
    )
    forbidden_content: tuple[str, ...] = ()
    modification_policy: ModificationPolicy = ModificationPolicy.UNKNOWN
    allowed_content_types: tuple[ContentType, ...] = ()
    watermark_required: bool | None = None
    music_usage: str | None = None

    @model_validator(mode="after")
    def _check_duration_bounds(self) -> ContentConstraints:
        if (
            self.min_duration_s is not None
            and self.max_duration_s is not None
            and self.min_duration_s > self.max_duration_s
        ):
            raise ValueError(
                f"min_duration_s ({self.min_duration_s}) exceeds "
                f"max_duration_s ({self.max_duration_s})"
            )
        return self


class AudienceRequirements(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    countries: tuple[str, ...] = Field(default=(), description="ISO 3166-1 alpha-2 codes.")
    languages: tuple[str, ...] = ()
    min_followers: int | None = None
    max_followers: int | None = None
    min_account_age_days: int | None = None
    min_engagement_rate: Decimal | None = None
    niches: tuple[str, ...] = ()


class PublicationRules(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    allowed_platforms: tuple[str, ...] = ()
    max_posts_per_account: int | None = None
    max_posts_per_day: int | None = None
    #: ISO-8601 strings; parsed at the boundary, kept as text in the spec so a
    #: half-understood date never becomes a silently wrong deadline.
    starts_at: str | None = None
    ends_at: str | None = None
    submission_deadline: str | None = None
    submission_url: str | None = None
    requires_original_account: bool | None = None


class RulesSpec(BaseModel):
    """The full parsed brief.

    Immutable. Re-parsing a changed brief produces a new ``RulesSpec`` at a new
    ``parser_version``; it never mutates the one a past decision was based on,
    because an audit trail that changes under you is not an audit trail.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: str = "1.0"
    advertiser: str | None = None
    summary: str | None = None
    category: str | None = None

    payout: PayoutTerms = PayoutTerms()
    content: ContentConstraints = ContentConstraints()
    audience: AudienceRequirements = AudienceRequirements()
    publication: PublicationRules = PublicationRules()
    rights_grant: RightsGrant | None = None

    #: Clauses the parser could not map onto this schema. Non-empty means the
    #: brief is only partially understood.
    unparsed_clauses: tuple[str, ...] = ()
    #: Free-text notes from the parser about what it was unsure of.
    parser_warnings: tuple[str, ...] = ()

    @property
    def is_fully_parsed(self) -> bool:
        return not self.unparsed_clauses and not self.parser_warnings

    def requires_human_review(self) -> bool:
        """True when the spec is too incomplete to act on automatically.

        Deliberately conservative: an unquantified payout or an unparsed clause
        sends the campaign to REVIEW_REQUIRED instead of through the automatic
        pipeline (SPEC 5.3).
        """
        return bool(self.unparsed_clauses) or not self.payout.is_quantified

    def permits_content_type(self, content_type: ContentType) -> bool:
        """Whether the brief allows a given production type.

        An empty ``allowed_content_types`` means the brief did not say. That
        yields ``False`` for republication types, which need explicit
        permission, and ``True`` for types that only produce original edits.
        """
        if self.content.allowed_content_types:
            return content_type in self.content.allowed_content_types
        if self.content.modification_policy is ModificationPolicy.NO_MODIFICATION:
            return content_type is ContentType.NO_MODIFICATION
        return not content_type.requires_rights_grant
