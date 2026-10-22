"""Every campaign on file, as a page rather than as a notification.

The alert store beside this one answers *what is new*: it walks the event log
behind a cursor and hands out one card per campaign, once. This answers a
different question - *what is there* - and the difference shows in every design
choice. There is no cursor, because a board is re-read, not drained; nothing is
consumed, because looking at a campaign twice is what a board is for; and the
row carries the campaign's **state** as well as its terms, because the operator
reading a board is choosing what to work on next and a card that cannot say
"this one is already waiting on you" is a card they have to open to find out.

**The two stores agree about what a campaign is worth.** Both read the current
``RulesSpec``, both take the listing's claims through
:func:`listing_facts_of`, and both label the site with the same fallback - so a
rate on the board and a rate on a phone are the same number from the same row.
The alert card and this share those readers rather than their own copies,
which is the defect this codebase has met before: two surfaces, two queries,
one of them quietly stale.

**Absence is a value here, exactly as it is on the card.** A campaign nobody
has paid to read has no summary, no niche and no rate, and the row says so with
``parsed=False`` rather than with three empty strings. A campaign somebody read
and could not understand is the other situation entirely, and it is the loud
one: ``parsed=True`` with no rate is a brief that quantified nothing.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from cros.campaign.discovery.site_source import listing_facts_of, materials_of
from cros.control.views import BoardPage, BoardPulse, BoardRow, CampaignView
from cros.core.domain.enums import Remedy
from cros.core.economics import CampaignScore
from cros.core.logging import get_logger
from cros.infrastructure.postgres.attention import AWAITING_HUMAN
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.models import Campaign
from cros.infrastructure.postgres.presentation import site_name_of, summary_for_a_person
from cros.infrastructure.postgres.scores import score_store

if TYPE_CHECKING:  # pragma: no cover - types only
    # Imported for annotations alone. The runtime import is inside
    # ``_decision_context`` and ``_decision`` on purpose: a board whose scoring
    # layer will not import must still draw every other figure, which is the
    # posture ``_estimate`` has taken since the board started pricing anything.
    from cros.core.domain.rules_spec import RulesSpec
    from cros.core.scoring.models import ScoreCard
    from cros.infrastructure.postgres.decisions import DecisionContext

logger = get_logger(__name__)

#: How much of a parser summary a row carries. The board shows it clamped to a
#: few lines and offers the rest on the campaign's own page, so this is a
#: transfer bound rather than a display one.
MAX_SUMMARY: int = 600

#: The most rows one page returns. A board is scrolled, not paged through, so
#: this is generous - but it is finite, because "every campaign" is a number
#: that grows and a page that fetches all of them fetches a spec for each.
MAX_ROWS: int = 200

#: ``AWAITING_HUMAN`` - the states a campaign is waiting on a person in - is
#: imported above rather than restated, for the reason this file exists: one
#: notion of "waiting on you", not two. It comes from ``attention`` rather than
#: from ``cros.control`` because the control package imports the whole service
#: on the way in, and a store must not pull a transport's dependencies.
#:
#: The states that are over, whichever way they went:
CLOSED: tuple[str, ...] = (
    "REJECTED_ETHICAL",
    "REJECTED_LEGAL",
    "REJECTED_RISK",
    "NOT_ELIGIBLE",
    "HUMAN_REJECTED",
    "EXPIRED",
    "ABANDONED",
    "KILLED",
    "COMPLETED",
)


class BoardStore:
    """Campaigns as a board reads them: all of them, with their terms."""

    def page(
        self,
        session: Session,
        *,
        bucket: str = "all",
        search: str | None = None,
        limit: int = 60,
        offset: int = 0,
    ) -> BoardPage:
        """One screenful of the board, newest first, with the total behind it.

        ``bucket`` narrows by what the operator is doing rather than by state
        name: *waiting* is everything a person has to answer, *live* is what is
        running, *closed* is what is over, *open* is everything not closed -
        which is the one somebody scanning for work wants and is not any single
        state.
        """
        limit = max(1, min(limit, MAX_ROWS))
        offset = max(0, offset)
        statement = self._filtered(bucket=bucket, search=search)
        total = int(
            session.execute(
                select(func.count()).select_from(statement.order_by(None).subquery())
            ).scalar_one()
        )
        rows: list[Campaign] = list(
            session.execute(
                statement.order_by(
                    Campaign.state_changed_at.desc().nullslast(),
                    Campaign.discovered_at.desc(),
                )
                .limit(limit)
                .offset(offset)
            ).scalars()
        )
        # Built once for the whole page and handed to every row. The account
        # inventory and the ruleset overlay are per-database, not per-campaign,
        # and a version of this that let each row fetch its own would be sixty
        # account inventories and sixty queries to draw one screen.
        context = _decision_context(session, [row.id for row in rows])
        return BoardPage(
            rows=tuple(self.row(session, row, context=context) for row in rows),
            total=total,
            offset=offset,
            bucket=bucket,
            search=search or None,
            counts=self.counts(session),
        )

    def counts(self, session: Session) -> dict[str, int]:
        """How many campaigns are in each bucket, at one instant.

        Counted rather than derived from the page: the page is capped and a
        number taken from it would say "60" for ever.
        """
        by_state = {
            str(state): int(count)
            for state, count in session.execute(
                select(Campaign.state, func.count()).group_by(Campaign.state)
            ).all()
        }
        total = sum(by_state.values())
        waiting = sum(by_state.get(state, 0) for state in AWAITING_HUMAN)
        closed = sum(by_state.get(state, 0) for state in CLOSED)
        return {
            "all": total,
            "waiting": waiting,
            "live": by_state.get("ACTIVE", 0),
            "closed": closed,
            "open": total - closed,
            "unread": by_state.get("DISCOVERED", 0) + by_state.get("DEDUPED", 0),
        }

    def pulse(self, session: Session) -> BoardPulse:
        """Whether the board has changed, in three cheap values.

        The question an open tab asks every twenty seconds, and it must stay
        cheap enough to be asked that often: one group-by for the counts and one
        row of two aggregates for the timestamps. No spec is loaded and nothing
        is priced, which is the difference between this and :meth:`page` - the
        page it would otherwise have to re-fetch to notice a new campaign is
        sixty specs and sixty scores.

        Both timestamps, because they answer different waits: ``newest_discovery``
        moves when a scrape finds something, and ``latest_change`` moves when the
        sweeper reads one - and an operator who pressed Refresh is waiting on the
        first while an operator who left the tab open is waiting on the second.
        """
        newest, changed = session.execute(
            select(func.max(Campaign.discovered_at), func.max(Campaign.state_changed_at))
        ).one()
        return BoardPulse(
            counts=self.counts(session),
            newest_discovery=newest,
            latest_change=changed,
        )

    def row(
        self,
        session: Session,
        campaign: Campaign,
        *,
        context: DecisionContext | None = None,
    ) -> BoardRow:
        """One campaign, everything a board shows about it.

        The spec is fetched once and five things are read off it, for the
        reason ``ControlPlane._view`` fetches it once: a lookup per field is
        the same row read five times per card and three hundred times per page.

        ``context`` is the page's shared half of the 0-100 decision - the
        account inventory, the ethical reviews, the external-ruleset overlay.
        Passed in by :meth:`page`, built for one campaign when absent, which is
        the single-card path (:meth:`get`) and costs the three queries once.
        """
        rules_row = campaign_rules_store.current(session, campaign.id)
        spec = None if rules_row is None else campaign_rules_store.spec_of(rules_row)
        score_row = score_store.current(session, campaign.id)
        estimate = (
            None if score_row is not None or rules_row is None else _estimate(session, campaign.id)
        )
        summary = (spec.summary or "").strip() if spec is not None else ""
        summary = summary_for_a_person(summary, url=campaign.url)
        score = estimate if score_row is None else score_store.score_of(score_row)
        decision = (
            None
            if spec is None
            else _decision(
                campaign,
                spec,
                score,
                context if context is not None else _decision_context(session, [campaign.id]),
            )
        )

        return BoardRow(
            view=CampaignView(
                campaign_id=campaign.id,
                title=campaign.title,
                state=campaign.state,
                advertiser=campaign.advertiser or (spec.advertiser if spec else None),
                url=campaign.url,
                state_reason=campaign.state_reason,
                score=score,
                score_is_estimate=score_row is None and estimate is not None,
                ends_at=campaign.ends_at,
                remedy=None if campaign.review_remedy is None else Remedy(campaign.review_remedy),
                unparsed_clauses=() if spec is None else spec.unparsed_clauses,
            ),
            site_name=site_name_of(campaign),
            source=campaign.source,
            discovered_at=campaign.discovered_at,
            last_update=campaign.state_changed_at,
            # ``parsed`` is the presence of a spec, and here that reading is
            # sound where the alert store's is not: the alert answers an
            # *event* ("somebody just read this") and a board answers the row
            # ("has anybody ever read this"). A parse that produced no spec at
            # all left the campaign short of PARSED, which the state says.
            parsed=spec is not None,
            summary=summary[:MAX_SUMMARY] or None,
            niches=tuple(spec.audience.niches) if spec is not None else (),
            rate=spec.payout.rate if spec is not None else None,
            currency=spec.payout.currency if spec is not None else "USD",
            payout_model=str(spec.payout.model_type) if spec is not None else "UNKNOWN",
            pool_total=spec.payout.pool_total if spec is not None else None,
            minimum_views=spec.payout.minimum_views if spec is not None else None,
            platforms=tuple(spec.publication.allowed_platforms) if spec is not None else (),
            platform_rates=(
                tuple((str(entry.platform), entry.rate) for entry in spec.payout.platform_rates)
                if spec is not None
                else ()
            ),
            needs_review=spec.requires_human_review() if spec is not None else False,
            listing_facts=listing_facts_of(campaign.extra),
            materials=materials_of(campaign.extra),
            decision=decision,
        )

    def _filtered(self, *, bucket: str, search: str | None) -> Select[Any]:
        statement = select(Campaign)
        if bucket == "waiting":
            statement = statement.where(Campaign.state.in_(AWAITING_HUMAN))
        elif bucket == "live":
            statement = statement.where(Campaign.state == "ACTIVE")
        elif bucket == "closed":
            statement = statement.where(Campaign.state.in_(CLOSED))
        elif bucket == "open":
            statement = statement.where(Campaign.state.not_in(CLOSED))
        elif bucket == "unread":
            statement = statement.where(Campaign.state.in_(("DISCOVERED", "DEDUPED")))

        term = (search or "").strip()
        if term:
            # Title and advertiser only. The brief is *in* the row and grepping
            # it would find campaigns by words nobody can see on the card,
            # which reads as the filter being broken.
            like = f"%{term}%"
            statement = statement.where(
                or_(Campaign.title.ilike(like), Campaign.advertiser.ilike(like))
            )
        return statement

    def get(self, session: Session, campaign_id: uuid.UUID) -> BoardRow | None:
        campaign = session.get(Campaign, campaign_id)
        return None if campaign is None else self.row(session, campaign)


def _estimate(session: Session, campaign_id: uuid.UUID) -> CampaignScore | None:
    """What this campaign is worth, for a row the scoring gate never reached.

    **Why a board prices anything at all.** It used to read the scoring gate's
    row and stop, so a campaign parked before that gate carried no number - and
    on 2026-09-25 that was 81 of the 82 campaigns at ``REVIEW_REQUIRED``: a
    board of blanks, on the screen where the operator picks what to look at. The
    engine is pure and the spec is already on file, so the number was always
    available; nobody was asking for it.

    Borrows the caller's session and the cached policy, so a page of sixty rows
    is sixty computations on one connection rather than sixty connections.

    Two ways to get ``None``, both ordinary and both meaning "no price to show":
    the estimator is not installed on this machine - the worker package pulls in
    the whole pipeline and the API must import without it, the same posture
    ``ControlPlane._preview`` takes - or there is nothing left to price. A board
    with no estimates is a board that reads exactly as it did before.
    """
    try:
        from cros.core.policies import load_economic_policy
        from cros.infrastructure.workers.campaign_tasks import estimate_score

        return estimate_score(
            session, campaign_id, now=datetime.now(UTC), policy=load_economic_policy()
        )
    except Exception as exc:
        logger.info("board.estimate_unavailable", campaign_id=str(campaign_id), error=str(exc))
        return None


def _decision_context(session: Session, campaign_ids: list[uuid.UUID]) -> DecisionContext | None:
    """The page's shared half of the 0-100 decision, or ``None``.

    ``None`` is not an error, and the board reads exactly as it did before 2026-
    10-04 when it happens: no SCORE on any card, every other figure unchanged.
    Same posture as :func:`_estimate`, and the same reason - a board must keep
    drawing when one of the things it draws cannot be computed.
    """
    try:
        from cros.infrastructure.postgres.decisions import context_for

        return context_for(session, campaign_ids, now=datetime.now(UTC))
    except Exception as exc:
        logger.info("board.decision_context_unavailable", error=str(exc))
        return None


def _decision(
    campaign: Campaign,
    spec: RulesSpec,
    score: CampaignScore | None,
    context: DecisionContext | None,
) -> ScoreCard | None:
    """SCORE, CONFIDENCE and RULE COVERAGE for one row.

    The economic ``score`` is passed in rather than recomputed: the row above
    already has it, stored or estimated, and pricing the campaign twice per card
    would double the one expensive thing on this page. No session, because every
    query this needs was already made once for the page - that is what
    ``context`` is.
    """
    if context is None:
        return None
    try:
        from cros.infrastructure.postgres.decisions import card_for

        return card_for(campaign, spec, score, context)
    except Exception as exc:
        logger.info("board.decision_unavailable", campaign_id=str(campaign.id), error=str(exc))
        return None


board_store = BoardStore()

__all__ = ["CLOSED", "MAX_ROWS", "MAX_SUMMARY", "BoardStore", "board_store", "site_name_of"]
