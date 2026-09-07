"""What has been spent, what has been earned, and which of the two is a fact.

Every number CROS reports about money already exists somewhere: ``costs`` holds
what each step cost, ``payouts`` holds what a campaign said it would pay and
what actually arrived, ``metrics`` holds what the posts got. What did not exist
was one place that adds them up across campaigns, which is the question an
operator asks first and the one the CLI answered last.

**The rule this module exists to hold down: an estimate is not a receipt.**

``costs`` carries two amounts per row - ``amount_estimated``, written when the
step ran from a price table, and ``amount_actual``, written when a bill was
seen. Summing them into one "spend" figure would produce a number that is part
measurement and part arithmetic on a stated price, and nothing downstream could
tell which. So :class:`Spend` keeps them apart and reports both, and a caller
that wants one number has to decide which one it means.

The same rule, one layer up: ``expected`` is what the brief's terms owe against
the views on file. ``received`` is money that arrived. They are different kinds
of claim and they are never added.

**Absence stays absent.** A campaign nobody has measured has ``views=None``,
not zero - the distinction between "nobody watched" and "nobody looked" is the
whole of what M7 was built to preserve, and a dashboard that rendered both as
``0`` would undo it at the one place a human reads it.

Nothing here queries anything. It is arithmetic over values a store handed it,
so it is pure, testable and outside the dependency direction the architecture
test enforces.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from cros.core.ports.usage import DEFAULT_CURRENCY, Money


@dataclass(frozen=True, slots=True)
class Spend:
    """What something cost, split by how well the cost is known.

    ``actual`` is money somebody was billed. ``estimated`` is what the price
    table said the step would cost and nothing has corrected since. A local
    FFmpeg render and a local Whisper transcription both record ``0`` as an
    *actual*, which is honest: nothing was billed. An LLM call records an
    estimate until a bill confirms it.
    """

    actual: Money = field(default_factory=Money.zero)
    estimated: Money = field(default_factory=Money.zero)

    @property
    def total(self) -> Money:
        """Both halves, for a caller that has read the split and wants the sum.

        Named ``total`` rather than ``spend`` so that no caller can reach it
        believing it is a measured figure.
        """
        return self.actual + self.estimated

    @property
    def is_measured(self) -> bool:
        """Nothing in here is an estimate."""
        return self.estimated.amount == 0

    def __add__(self, other: Spend) -> Spend:
        return Spend(actual=self.actual + other.actual, estimated=self.estimated + other.estimated)


@dataclass(frozen=True, slots=True)
class CampaignLedger:
    """One campaign's money, and the work behind it.

    Ordered as the operator reads it: what it is, what it cost, what it owes,
    what it paid, and how much of the world was actually observed.
    """

    campaign_id: UUID
    title: str
    state: str
    spend: Spend = field(default_factory=Spend)
    #: What the brief's own terms owe against the views on file. A claim, not
    #: a receipt: reconciliation computes it, the advertiser has not agreed it.
    expected: Money = field(default_factory=Money.zero)
    #: Money that arrived and was recorded by a person reading a statement.
    received: Money = field(default_factory=Money.zero)
    clips: int = 0
    posts: int = 0
    live_posts: int = 0
    #: Summed credited views across this campaign's posts, or ``None`` when no
    #: post has ever been measured. Zero means measured at zero.
    views: int | None = None
    #: Summed views the *publishing* platform reported, or ``None`` when no
    #: post has been read. Kept apart from ``views`` because the two are
    #: different claims about different things: YouTube says how many people
    #: watched, and the campaign platform says how many of those it will pay
    #: for. They are routinely not the same number, and they arrive days apart
    #: - the publisher's is polled every few minutes, the campaign's is typed
    #: in off a dashboard by a human. Summing them together would produce a
    #: figure that is neither.
    observed_views: int | None = None

    @property
    def outstanding(self) -> Money:
        """Owed and not yet arrived. Negative means more came than was claimed."""
        return self.expected - self.received

    @property
    def net(self) -> Money:
        """Received minus everything spent, estimates included.

        The pessimistic reading on purpose: an estimate that turns out to be
        low costs money, and a net figure that flattered itself by dropping the
        unconfirmed half would be wrong in the expensive direction.
        """
        return self.received - self.spend.total

    @property
    def is_measured(self) -> bool:
        """Every figure here rests on something observed rather than stated."""
        return self.spend.is_measured and self.views is not None


@dataclass(frozen=True, slots=True)
class Ledger:
    """Every campaign's money at one moment, plus the spend that belongs to none.

    ``unattributed`` is not a rounding bucket. Some costs genuinely have no
    campaign - a transcription run against footage before any brief claimed it,
    a model call made by the sweeper - and folding them into a campaign would
    invent an attribution. Folding them out of the totals would understate what
    the operation costs. So they are named, counted, and included in the total.
    """

    at: datetime
    currency: str = DEFAULT_CURRENCY
    campaigns: tuple[CampaignLedger, ...] = ()
    unattributed: Spend = field(default_factory=Spend)

    @property
    def spend(self) -> Spend:
        """Everything spent, attributed or not."""
        total = self.unattributed
        for campaign in self.campaigns:
            total = total + campaign.spend
        return total

    @property
    def expected(self) -> Money:
        return self._sum(campaign.expected for campaign in self.campaigns)

    @property
    def received(self) -> Money:
        return self._sum(campaign.received for campaign in self.campaigns)

    @property
    def outstanding(self) -> Money:
        return self.expected - self.received

    @property
    def net(self) -> Money:
        return self.received - self.spend.total

    @property
    def views(self) -> int | None:
        """Total credited views, or ``None`` when nothing anywhere was measured.

        Not ``sum(... or 0)``: a portfolio in which no post has ever been read
        has no view total, and printing ``0`` would say every post was watched
        by nobody. One measured campaign is enough to make the sum meaningful,
        and the unmeasured ones then contribute nothing to it - which is the
        same understatement any partial reading carries, and is why the
        dashboard also prints how many posts have never been measured.
        """
        measured = [c.views for c in self.campaigns if c.views is not None]
        return sum(measured) if measured else None

    @property
    def observed_views(self) -> int | None:
        """Total views the publishing platforms reported, or ``None``.

        The same absence rule as :attr:`views`, over the other number. This is
        the one that exists first and usually alone: the measurement sweep
        fills it by itself, while a credited count waits on somebody reading a
        campaign dashboard. A page that printed only the credited total said
        "nothing measured yet" about a system holding hundreds of real views.
        """
        measured = [c.observed_views for c in self.campaigns if c.observed_views is not None]
        return sum(measured) if measured else None

    @property
    def posts(self) -> int:
        return sum(campaign.posts for campaign in self.campaigns)

    @property
    def live_posts(self) -> int:
        return sum(campaign.live_posts for campaign in self.campaigns)

    @property
    def clips(self) -> int:
        return sum(campaign.clips for campaign in self.campaigns)

    @property
    def cost_per_thousand_views(self) -> Decimal | None:
        """What a thousand views has cost so far, or ``None`` without views.

        The one derived rate worth printing, because it is the number that says
        whether the machine is affordable independently of whether any campaign
        has paid yet. Undefined at zero views rather than infinite: nothing has
        been bought, so nothing has a price.
        """
        return self._per_thousand(self.views)

    @property
    def cost_per_thousand_observed_views(self) -> Decimal | None:
        """The same rate against views seen rather than views credited.

        Both are printed, and which one a reader gets depends on what exists.
        The credited rate answers "what did a paid view cost"; this one answers
        "what did a view cost", and until a campaign platform credits anything
        it is the only one of the two that can be answered at all.
        """
        return self._per_thousand(self.observed_views)

    def _per_thousand(self, views: int | None) -> Decimal | None:
        if not views:
            return None
        return (self.spend.total.amount / Decimal(views) * Decimal(1000)).quantize(
            Decimal("0.0001")
        )

    def _sum(self, amounts: Iterable[Money]) -> Money:
        total = Money.zero(self.currency)
        for amount in amounts:
            total = total + amount
        return total


__all__ = ["CampaignLedger", "Ledger", "Spend"]
