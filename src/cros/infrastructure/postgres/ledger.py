"""Reading the money out of the database, campaign by campaign.

Five tables answer the dashboard's question and none of them answers it alone:
``costs`` knows what was spent, ``payouts`` what was owed and what arrived,
``posts`` and ``clips`` how much work there was, ``metrics`` what the world did
with it. This assembles them, and hands
:class:`~cros.core.economics.ledger.Ledger` the values to do the arithmetic on.

**Six queries, not one per campaign.** The obvious implementation walks the
campaigns and asks five questions about each, which is fine at three campaigns
and is a hundred round trips at twenty. Everything below aggregates in SQL and
joins in Python on the campaign id, so the cost of the page does not grow with
the portfolio.

**The one thing deliberately left in Python: the two view counts.** "The
newest observation that *carries* a number" is a rule
:meth:`MetricStore.latest_credited_views` already states once, and a window
function here restating it would be a second opinion about the number the whole
of M7 exists to have exactly one answer to. It is done with one query over all
posts rather than one per post - the rule is reused, the round trips are not.
The same rule runs over ``metrics.views``, and for the same reason: the newest
reading of a post is frequently a human typing a credited figure in, which
carries no view count, and letting that silence erase what the platform said an
hour earlier would turn a measured post back into an unmeasured one.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import Select, func, select
from sqlalchemy.orm import InstrumentedAttribute, Session

from cros.core.clock import Clock, SystemClock
from cros.core.domain.enums import PayoutState, PostState
from cros.core.economics.ledger import CampaignLedger, Ledger, Spend
from cros.core.ports.usage import DEFAULT_CURRENCY, Money
from cros.infrastructure.postgres.models import Campaign, Clip, Cost, Metric, Payout, Post

#: Payout states whose ``amount`` is money that actually arrived. ``EXPECTED``
#: is a claim and ``MISSING`` is its absence; neither is a receipt. ``PARTIAL``
#: is: some of it came, and ``amount`` is the part that did.
_RECEIVED_STATES: tuple[str, ...] = (PayoutState.RECEIVED.value, PayoutState.PARTIAL.value)


class LedgerStore:
    """Assembles the portfolio's money at one moment."""

    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    def ledger(self, session: Session, *, currency: str = DEFAULT_CURRENCY) -> Ledger:
        """Every campaign that has cost or earned anything, and the totals.

        Campaigns with no money and no work are omitted rather than listed at
        zero: a dashboard whose first screen is forty rows of zeroes is a
        dashboard nobody scrolls, and a campaign the gates rejected before it
        cost anything has nothing to report here. It is still in ``/queue``,
        which is where a campaign's *state* is read.
        """
        spend_by_campaign, unattributed = self._spend(session, currency)
        expected, received = self._payouts(session, currency)
        clips = self._counts(
            session, select(Clip.campaign_id, func.count()).group_by(Clip.campaign_id)
        )
        posts = self._counts(
            session, select(Post.campaign_id, func.count()).group_by(Post.campaign_id)
        )
        live = self._counts(
            session,
            select(Post.campaign_id, func.count())
            .where(Post.state == PostState.LIVE.value)
            .group_by(Post.campaign_id),
        )
        views = self._credited_views(session)
        observed = self._latest_per_campaign(session, Metric.views)

        involved = (
            set(spend_by_campaign)
            | set(expected)
            | set(received)
            | set(clips)
            | set(posts)
            | set(views)
            | set(observed)
        )
        if not involved:
            return Ledger(at=self._clock.now(), currency=currency, unattributed=unattributed)

        titles = {
            row.id: (row.title or "(untitled)", row.state)
            for row in session.execute(select(Campaign).where(Campaign.id.in_(involved))).scalars()
        }

        lines = [
            CampaignLedger(
                campaign_id=campaign_id,
                title=titles.get(campaign_id, ("(deleted campaign)", "?"))[0],
                state=titles.get(campaign_id, ("(deleted campaign)", "?"))[1],
                spend=spend_by_campaign.get(campaign_id, Spend()),
                expected=expected.get(campaign_id, Money.zero(currency)),
                received=received.get(campaign_id, Money.zero(currency)),
                clips=clips.get(campaign_id, 0),
                posts=posts.get(campaign_id, 0),
                live_posts=live.get(campaign_id, 0),
                views=views.get(campaign_id),
                observed_views=observed.get(campaign_id),
            )
            for campaign_id in involved
        ]
        # Biggest net loss first: the dashboard's job is to put what is costing
        # money at the top, and a campaign that has earned is one the operator
        # does not need to look at today.
        lines.sort(key=lambda line: line.net.amount)

        return Ledger(
            at=self._clock.now(),
            currency=currency,
            campaigns=tuple(lines),
            unattributed=unattributed,
        )

    # --- The five reads -----------------------------------------------------

    def _spend(
        self, session: Session, currency: str
    ) -> tuple[dict[uuid.UUID, Spend], Spend]:
        """Actual and estimated spend per campaign, plus what belongs to none.

        ``amount_actual`` and ``amount_estimated`` are summed separately and
        stay separate all the way to the screen: a row carrying both is a
        prediction that was later corrected, and adding them would count that
        spend twice.
        """
        rows = session.execute(
            select(
                Cost.campaign_id,
                func.coalesce(func.sum(Cost.amount_actual), 0),
                func.coalesce(
                    func.sum(Cost.amount_estimated).filter(Cost.amount_actual.is_(None)), 0
                ),
            )
            .where(Cost.currency == currency)
            .group_by(Cost.campaign_id)
        ).all()

        by_campaign: dict[uuid.UUID, Spend] = {}
        unattributed = Spend(actual=Money.zero(currency), estimated=Money.zero(currency))
        for campaign_id, actual, estimated in rows:
            spend = Spend(
                actual=Money(Decimal(actual), currency),
                estimated=Money(Decimal(estimated), currency),
            )
            if campaign_id is None:
                unattributed = spend
            else:
                by_campaign[campaign_id] = spend
        return by_campaign, unattributed

    def _payouts(
        self, session: Session, currency: str
    ) -> tuple[dict[uuid.UUID, Money], dict[uuid.UUID, Money]]:
        """What each campaign owes, and what each has actually sent.

        ``expected_amount`` rather than ``amount`` for the claim: ``amount`` on
        an ``EXPECTED`` row is the same number, but on a ``PARTIAL`` row it is
        the part that arrived, and reading it as the claim would report a
        campaign that half-paid as a campaign that owes half.
        """
        rows = session.execute(
            select(
                Payout.campaign_id,
                func.coalesce(
                    func.sum(func.coalesce(Payout.expected_amount, Payout.amount)), 0
                ),
                func.coalesce(
                    func.sum(Payout.amount).filter(Payout.state.in_(_RECEIVED_STATES)), 0
                ),
            )
            .where(Payout.currency == currency)
            .group_by(Payout.campaign_id)
        ).all()

        expected: dict[uuid.UUID, Money] = {}
        received: dict[uuid.UUID, Money] = {}
        for campaign_id, owed, paid in rows:
            expected[campaign_id] = Money(Decimal(owed), currency)
            received[campaign_id] = Money(Decimal(paid), currency)
        return expected, received

    def _counts(
        self, session: Session, statement: Select[tuple[uuid.UUID | None, int]]
    ) -> dict[uuid.UUID, int]:
        """A ``campaign_id -> count`` map, skipping the unattributed bucket.

        Clips and posts can carry a null campaign - a clip cut from footage
        before any brief claimed it - and there is no campaign row to hang the
        count on. They are counted in no line, which is correct: this column
        says "this campaign's work", not "all work".
        """
        return {
            campaign_id: int(count)
            for campaign_id, count in session.execute(statement).all()
            if campaign_id is not None
        }

    def _credited_views(self, session: Session) -> dict[uuid.UUID, int]:
        """Credited views per campaign, over every post that has any.

        One query for every post's readings, ordered newest first, then the
        first credited number per post is taken in Python - which is the rule
        :meth:`MetricStore.latest_credited_views` states, applied to all posts
        at once instead of one at a time.

        A campaign absent from the result has had nothing credited, which the
        ledger renders as ``None`` rather than zero.
        """
        return self._latest_per_campaign(session, Metric.credited_views)

    def _latest_per_campaign(
        self, session: Session, column: InstrumentedAttribute[int | None]
    ) -> dict[uuid.UUID, int]:
        """Sum, per campaign, each post's newest reading that carries ``column``.

        One function for both view counts rather than two near-copies: they
        differ only in which column is read, and the part worth getting right -
        newest *carrying* row per post, absent campaigns left absent - is the
        part that would have been duplicated.
        """
        rows = session.execute(
            select(Post.campaign_id, Metric.post_id, column)
            .join(Post, Post.id == Metric.post_id)
            .where(column.is_not(None), Post.campaign_id.is_not(None))
            .order_by(Metric.observed_at.desc(), Metric.created_at.desc())
        ).all()

        seen: set[uuid.UUID] = set()
        totals: dict[uuid.UUID, int] = defaultdict(int)
        for campaign_id, post_id, value in rows:
            if post_id in seen or campaign_id is None or value is None:
                continue
            seen.add(post_id)
            totals[campaign_id] += int(value)
        return dict(totals)


ledger_store = LedgerStore()
