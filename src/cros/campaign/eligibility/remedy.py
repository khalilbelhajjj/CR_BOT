"""What would make an ineligible campaign runnable (SPEC 17).

:mod:`cros.campaign.eligibility.engine` answers "may any account we own run
this?". This module answers the question an operator actually has when the
answer is no: **what do I do about it?**

The design decision worth stating, because it is not the obvious one: the
remedy is computed from **the brief, not from the rejections**. It is tempting
to read the rejection codes and infer a fix from them - every account failed
``platform_not_allowed``, therefore make an account on the right platform - but
that reasoning is wrong in a way that only shows up later. ``_first_failure``
reports one failure per account, so an account rejected for its platform may
also be short of followers, and a remedy inferred from the visible code would
send the operator off to create a channel that fails the brief for a reason
nobody mentioned.

So the question asked here is a property of the brief alone:

    **Would a channel created today satisfy this brief?**

A channel created today has zero followers, zero days of age and no engagement
history, and it has whatever platform, niche, country and language its owner
chooses at creation. That splits every audience requirement cleanly in two:

* **Choosable** - platform, niche, country, language, a *ceiling* on followers.
  A new channel meets these by construction, because the operator picks them.
* **Earned** - a follower minimum, a minimum account age, a minimum engagement
  rate. No new channel meets these, and no amount of setting it up correctly
  changes that.

One earned requirement is enough to make :data:`Remedy.NEW_CHANNEL` a lie, and
the assessment says :data:`Remedy.ESTABLISHED_CHANNEL` instead - which is not
actionable, and is therefore rendered as an explanation rather than a button.

The rejections are still read, but for exactly one thing: whether any account
was turned away because a metric the brief tests is **unknown**. That case
outranks everything else. An account whose follower count failed to refresh
might already qualify, and telling someone to build a second channel when they
may already own a suitable one is the most expensive wrong answer available.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from cros.campaign.eligibility.models import AccountRejection
from cros.core.domain.enums import Remedy
from cros.core.domain.rules_spec import AudienceRequirements, RulesSpec

#: Rejection codes ending here mean "the brief tests this and we do not know
#: it", never "the account fails it". The engine writes them as
#: ``<field>_unknown``; matching on the suffix keeps the two modules from
#: sharing a second list that could drift.
_UNKNOWN_SUFFIX = "_unknown"


@dataclass(frozen=True, slots=True)
class ChannelSpec:
    """The channel to create, as far as the brief pins it down.

    Every field is a *constraint from the brief*, not a recommendation of
    ours. Where the brief says nothing the field is empty and the rendered
    instruction says the choice is free - because "the brief does not name a
    country" and "the brief wants any country" are the same fact, and inventing
    a country to fill the line would be inventing text (the rule the whole
    eligibility module is built on).
    """

    platforms: tuple[str, ...] = ()
    niches: tuple[str, ...] = ()
    countries: tuple[str, ...] = ()
    languages: tuple[str, ...] = ()
    #: A ceiling the new channel must stay under. Rare, and worth naming when
    #: present: some briefs pay only micro-accounts, and an operator who links
    #: their largest channel to such a campaign has done the wrong work.
    max_followers: int | None = None

    @property
    def is_unconstrained(self) -> bool:
        """True when the brief pins nothing down about the channel to make."""
        return (
            not any((self.platforms, self.niches, self.countries, self.languages))
            and self.max_followers is None
        )

    def lines(self) -> list[str]:
        """The channel to create, one requirement per line.

        Rendered rather than summarised into a sentence: an operator reading
        this on a phone is about to go and create an account, and a checklist
        is what that task wants.
        """
        if self.is_unconstrained:
            return [
                "The brief names no platform, niche, country or language, so any "
                "channel you link will be tested against it."
            ]
        out: list[str] = []
        if self.platforms:
            out.append(f"Platform: {' or '.join(self.platforms)}")
        if self.niches:
            out.append(f"Niche: {' or '.join(self.niches)}")
        if self.countries:
            out.append(f"Country: {' or '.join(self.countries)}")
        if self.languages:
            out.append(f"Language: {' or '.join(self.languages)}")
        if self.max_followers is not None:
            out.append(f"Followers: at most {self.max_followers:,}")
        return out

    def payload(self) -> dict[str, Any]:
        return {
            "platforms": list(self.platforms),
            "niches": list(self.niches),
            "countries": list(self.countries),
            "languages": list(self.languages),
            "max_followers": self.max_followers,
        }


@dataclass(frozen=True, slots=True)
class RemedyAssessment:
    """One remedy, with everything needed to explain and act on it."""

    remedy: Remedy
    #: The requirements a channel created today could not meet, in words.
    #: Non-empty exactly when the remedy is ``ESTABLISHED_CHANNEL``.
    blockers: tuple[str, ...] = ()
    #: What to create. Present only for ``NEW_CHANNEL`` - attaching a channel
    #: spec to a remedy that is not "make a channel" would invite a caller to
    #: render build-me-this instructions under a heading that says something
    #: else.
    channel: ChannelSpec | None = None
    #: The account facts to establish first. Present only for
    #: ``RESOLVE_UNKNOWNS``.
    unknowns: tuple[str, ...] = ()

    @property
    def is_actionable(self) -> bool:
        return self.remedy.is_actionable

    def explain(self) -> str:
        """One paragraph, the whole instruction. Written for a phone screen."""
        if self.remedy is Remedy.NEW_CHANNEL:
            channel = self.channel or ChannelSpec()
            return (
                "This campaign requires a new dedicated channel: no account currently "
                "qualifies, and the brief asks for nothing a channel created today "
                f"could not have. {'; '.join(channel.lines())}"
            )
        if self.remedy is Remedy.RESOLVE_UNKNOWNS:
            return (
                "An account on file may already qualify - CROS cannot tell, because "
                "the brief tests facts that are not established: "
                f"{'; '.join(self.unknowns)}. Establish them before creating anything new."
            )
        if self.remedy is Remedy.ESTABLISHED_CHANNEL:
            return (
                "This brief needs an account with history, so a new channel would not "
                f"qualify either: {'; '.join(self.blockers)}."
            )
        return "No account qualifies, and nothing CROS can name would change that."

    def payload(self) -> dict[str, Any]:
        return {
            "remedy": self.remedy.value,
            "actionable": self.is_actionable,
            "blockers": list(self.blockers),
            "unknowns": list(self.unknowns),
            "channel": None if self.channel is None else self.channel.payload(),
        }


def assess(rules: RulesSpec, rejections: Sequence[AccountRejection] = ()) -> RemedyAssessment:
    """What the operator would have to change for this brief to be runnable.

    Called only when nothing qualified. On the approving path there is nothing
    to remedy, and computing one anyway would put a fix on a card next to a
    campaign that does not need one.
    """
    unknowns = _unknowns(rejections)
    if unknowns:
        # Ranked above everything: a missing number may be hiding an account
        # that already passes, and one refresh is cheaper than one channel.
        return RemedyAssessment(remedy=Remedy.RESOLVE_UNKNOWNS, unknowns=unknowns)

    blockers = _earned_requirements(rules.audience)
    if blockers:
        return RemedyAssessment(remedy=Remedy.ESTABLISHED_CHANNEL, blockers=blockers)

    return RemedyAssessment(remedy=Remedy.NEW_CHANNEL, channel=_channel_spec(rules))


# =============================================================================
# The two halves of an audience requirement
# =============================================================================


def _earned_requirements(audience: AudienceRequirements) -> tuple[str, ...]:
    """Requirements a channel created today cannot meet, however it is set up.

    A zero or negative threshold is not a blocker. ``min_followers=0`` is a
    requirement every account meets including one made a minute ago, and
    reporting it as the reason a new channel would fail would be false.
    """
    out: list[str] = []
    if _is_positive(audience.min_followers):
        out.append(f"the brief needs at least {audience.min_followers:,} followers")
    if _is_positive(audience.min_account_age_days):
        out.append(
            f"the brief needs an account at least {audience.min_account_age_days} day(s) old"
        )
    if _is_positive(audience.min_engagement_rate):
        out.append(
            f"the brief needs an engagement rate of at least {audience.min_engagement_rate}, "
            "which a channel with no posts does not have"
        )
    return tuple(out)


def _channel_spec(rules: RulesSpec) -> ChannelSpec:
    """The choosable half of the brief, copied out verbatim.

    Nothing is normalised, ordered or prettified here. These strings go on a
    card an operator reads while creating an account, and the closest thing to
    the truth is the brief's own words.
    """
    audience = rules.audience
    return ChannelSpec(
        platforms=tuple(rules.publication.allowed_platforms),
        niches=tuple(audience.niches),
        countries=tuple(audience.countries),
        languages=tuple(audience.languages),
        max_followers=audience.max_followers,
    )


def _unknowns(rejections: Sequence[AccountRejection]) -> tuple[str, ...]:
    """Which accounts were turned away for a fact we simply do not hold.

    De-duplicated by code and account so a card cannot grow one line per
    account per metric, but the account label is kept: "refresh the follower
    count" is not an instruction until it says *whose*.
    """
    seen: set[tuple[str, str]] = set()
    out: list[str] = []
    for rejection in rejections:
        if not rejection.code.endswith(_UNKNOWN_SUFFIX):
            continue
        key = (rejection.label, rejection.code)
        if key in seen:
            continue
        seen.add(key)
        field = rejection.code[: -len(_UNKNOWN_SUFFIX)]
        out.append(f"{rejection.label}: {field.replace('_', ' ')} is not established")
    return tuple(out)


def _is_positive(value: int | Decimal | None) -> bool:
    return value is not None and value > 0
