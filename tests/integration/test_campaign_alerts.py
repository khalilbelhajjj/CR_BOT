"""One card per parsed campaign, against a real database.

The unit tests hold down the card's wording and the alerter's cursor discipline
with a stubbed store. What only a real database can answer is whether the store
*reads the right rows*: a cursor over an append-only log, joined to a campaign
and to the spec its parse produced.

Four things are worth the round trip:

* the cursor advances past what was read, and a campaign is never alerted twice;
* two events written in the same microsecond are both read, which is what the
  ``(occurred_at, id)`` pair exists for and what a timestamp alone gets wrong;
* the terms on the card come from the *current* spec, so a re-parse between the
  event and the drain puts the newer rate on the phone;
* a campaign whose parse produced nothing reaches the operator saying so, rather
  than not reaching them at all.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest import mock

import pytest
from sqlalchemy.orm import Session

from cros.core.domain.enums import CampaignState
from cros.core.domain.events import Actor, ActorKind, EntityType, EventType
from cros.core.domain.rules_spec import (
    AudienceRequirements,
    PayoutModel,
    PayoutTerms,
    RulesSpec,
)
from cros.core.ports.brief_parser import ParseResult
from cros.infrastructure.postgres import campaign_alerts as campaign_alerts_module
from cros.infrastructure.postgres.audit import audit_log
from cros.infrastructure.postgres.campaign_alerts import (
    CURSOR_FLAG,
    CampaignAlertStore,
)
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.flags import flag_store
from cros.infrastructure.postgres.models import Campaign

pytestmark = pytest.mark.integration

#: Only a floor. The moment a test's own events are written at is read back
#: from the cursor - see :func:`_after_the_history` - because this database is
#: shared and not empty: sibling suites commit ``CAMPAIGN_PARSED`` rows at the
#: wall clock, so a constant here means the test's events land *behind* the
#: cursor a first run just set and nothing is ever pending. The suite passed
#: alone and failed after its own leftovers were on file, which is the whole
#: bug in one sentence.
NOW = datetime(2026, 9, 18, 12, 0, tzinfo=UTC)


def _campaign(session: Session, *, title: str, source: str, **extra: object) -> uuid.UUID:
    row = Campaign(
        source=source,
        external_id=f"{title}#{uuid.uuid4().hex[:8]}",
        url="https://whop.com/c/gaming",
        title=title,
        raw_brief="Pays 2 USD per 1000 views on TikTok.",
        content_hash=uuid.uuid4().hex,
        state=CampaignState.DISCOVERED.value,
        state_reason="ingested by a test",
        state_changed_at=NOW,
        discovered_at=NOW,
        extra=dict(extra),
    )
    session.add(row)
    session.flush()
    return row.id


def _spec(*, rate: str | None = "2", summary: str | None = "Clip the highlights") -> RulesSpec:
    return RulesSpec(
        summary=summary,
        payout=PayoutTerms(
            model_type=PayoutModel.PER_THOUSAND_VIEWS,
            rate=Decimal(rate) if rate is not None else None,
        ),
        audience=AudienceRequirements(niches=("gaming", "fps")),
    )


def _parsed(
    session: Session,
    campaign_id: uuid.UUID,
    *,
    spec: RulesSpec | None = None,
    at: datetime | None = None,
) -> None:
    """The two writes ``parse_campaign`` makes: the spec, then the event.

    ``at`` defaults to just past the cursor rather than to a constant, so the
    event is news whatever else this database already holds.
    """
    at = at or _after_the_history(session)
    if spec is not None:
        campaign_rules_store.save(
            session,
            campaign_id=campaign_id,
            result=ParseResult(
                rules=spec,
                parser_version="test-1",
                model_id="ollama:qwen2.5:14b",
                content_hash=uuid.uuid4().hex,
            ),
        )
    audit_log.record(
        session,
        event_type=EventType.CAMPAIGN_PARSED,
        entity_type=EntityType.CAMPAIGN,
        entity_id=campaign_id,
        actor=Actor.llm("ollama:qwen2.5:14b"),
        reason="Brief parsed into a RulesSpec.",
        occurred_at=at,
    )
    session.flush()


def _discovered(
    session: Session,
    campaign_id: uuid.UUID,
    *,
    at: datetime | None = None,
) -> None:
    """The event a sweep writes when it ingests a campaign it has not read.

    No spec, because nobody has paid to read the brief. That is the whole
    difference between this and :func:`_parsed`, and the difference the card
    has to survive.
    """
    at = at or _after_the_history(session)
    audit_log.record(
        session,
        event_type=EventType.CAMPAIGN_DISCOVERED,
        entity_type=EntityType.CAMPAIGN,
        entity_id=campaign_id,
        actor=Actor(ActorKind.SYSTEM, "discovery:site:contentrewards"),
        reason="Campaign ingested from site:contentrewards",
        occurred_at=at,
    )
    session.flush()


def _start_at_now(session: Session) -> datetime:
    """Put the cursor past everything already on file, as a first run does.

    Returns the moment a test's own events must be written at to be read.
    """
    CampaignAlertStore().start_from_now(session)
    session.flush()
    return _after_the_history(session)


def _after_the_history(session: Session) -> datetime:
    """One second past wherever the cursor is, or ``NOW`` on an empty log."""
    stored = flag_store.get(session, CURSOR_FLAG) or {}
    raw = stored.get("occurred_at")
    if not isinstance(raw, str):
        return NOW
    return datetime.fromisoformat(raw).astimezone(UTC) + timedelta(seconds=1)


class TestWhatReachesThePhone:
    def test_a_parsed_campaign_arrives_with_its_terms(self, db_session: Session) -> None:
        _start_at_now(db_session)
        store = CampaignAlertStore()
        campaign_id = _campaign(
            db_session, title="Gaming clips", source="site:whop", site_name="Whop"
        )
        _parsed(db_session, campaign_id, spec=_spec())

        batch = store.pending(db_session)

        assert [a.campaign_id for a in batch.alerts] == [campaign_id]
        alert = batch.alerts[0]
        assert alert.title == "Gaming clips"
        # The display name the site scraper wrote onto the row, not "site:whop".
        assert alert.site_name == "Whop"
        assert alert.summary == "Clip the highlights"
        assert alert.niches == ("gaming", "fps")
        assert alert.rate == Decimal("2")
        assert alert.payout_model == PayoutModel.PER_THOUSAND_VIEWS.value
        assert alert.needs_review is False

    def test_an_ingress_with_no_display_name_still_says_where_it_came_from(
        self, db_session: Session
    ) -> None:
        _start_at_now(db_session)
        campaign_id = _campaign(db_session, title="Forwarded brief", source="email")
        _parsed(db_session, campaign_id, spec=_spec())

        alert = CampaignAlertStore().pending(db_session).alerts[0]

        assert alert.site_name == "email"

    def test_a_campaign_nobody_could_parse_still_reaches_the_operator(
        self, db_session: Session
    ) -> None:
        """Saying so, rather than not arriving.

        This is the campaign the operator most needs to see: the parse failed,
        so no gate will decide it and only a human can.
        """
        _start_at_now(db_session)
        campaign_id = _campaign(db_session, title="Unreadable", source="site:whop")
        _parsed(db_session, campaign_id, spec=None)

        alert = CampaignAlertStore().pending(db_session).alerts[0]

        assert alert.summary is None
        assert alert.rate is None
        assert alert.needs_review is True

    def test_an_unquantified_payout_is_flagged_for_review(self, db_session: Session) -> None:
        _start_at_now(db_session)
        campaign_id = _campaign(db_session, title="No rate stated", source="site:whop")
        _parsed(db_session, campaign_id, spec=_spec(rate=None))

        alert = CampaignAlertStore().pending(db_session).alerts[0]

        assert alert.rate is None
        assert alert.needs_review is True

    def test_the_card_carries_the_newest_spec_not_the_one_at_the_event(
        self, db_session: Session
    ) -> None:
        """A re-parse between the event and the drain puts the newer rate on the
        phone, which is the only honest choice: the old one is superseded."""
        _start_at_now(db_session)
        campaign_id = _campaign(db_session, title="Re-parsed", source="site:whop")
        _parsed(db_session, campaign_id, spec=_spec(rate="2"))
        campaign_rules_store.save(
            db_session,
            campaign_id=campaign_id,
            result=ParseResult(
                rules=_spec(rate="4"),
                parser_version="test-2",
                model_id="ollama:qwen2.5:14b",
                content_hash=uuid.uuid4().hex,
            ),
        )
        db_session.flush()

        alert = CampaignAlertStore().pending(db_session).alerts[0]

        assert alert.rate == Decimal("4")


class TestTheCursor:
    def test_a_campaign_is_alerted_once(self, db_session: Session) -> None:
        _start_at_now(db_session)
        store = CampaignAlertStore()
        campaign_id = _campaign(db_session, title="Once only", source="site:whop")
        _parsed(db_session, campaign_id, spec=_spec())

        first = store.pending(db_session)
        store.advance_past(db_session, first)
        db_session.flush()
        second = store.pending(db_session)

        assert len(first.alerts) == 1
        assert second.is_empty

    def test_two_events_in_the_same_microsecond_are_both_read(self, db_session: Session) -> None:
        """What the ``(occurred_at, id)`` pair exists for.

        One pipeline run writes several events at once, and a cursor holding
        only a timestamp would either re-send them or skip them depending on
        which side of the comparison it fell.
        """
        same_instant = _start_at_now(db_session)
        store = CampaignAlertStore()
        first = _campaign(db_session, title="Twin A", source="site:whop")
        second = _campaign(db_session, title="Twin B", source="site:whop")
        _parsed(db_session, first, spec=_spec(), at=same_instant)
        _parsed(db_session, second, spec=_spec(), at=same_instant)

        batch = store.pending(db_session)

        assert {a.title for a in batch.alerts} == {"Twin A", "Twin B"}

        store.advance_past(db_session, batch)
        db_session.flush()
        assert store.pending(db_session).is_empty

    def test_the_cap_names_what_it_did_not_send(self, db_session: Session) -> None:
        """A sweep finding forty campaigns must not buzz forty times, and must
        not lose the remainder either."""
        _start_at_now(db_session)
        store = CampaignAlertStore()
        for index in range(4):
            campaign_id = _campaign(db_session, title=f"Campaign {index}", source="site:whop")
            _parsed(db_session, campaign_id, spec=_spec())

        batch = store.pending(db_session, limit=2)

        assert len(batch.alerts) == 2
        assert batch.overflow == 2

        store.advance_past(db_session, batch)
        db_session.flush()
        assert len(store.pending(db_session, limit=2).alerts) == 2

    def test_the_first_run_skips_the_history(self, db_session: Session) -> None:
        """Turning the feature on must not replay every campaign ever parsed."""
        store = CampaignAlertStore()
        campaign_id = _campaign(db_session, title="Ancient history", source="site:whop")
        _parsed(db_session, campaign_id, spec=_spec())

        assert store.has_cursor(db_session) is False
        store.start_from_now(db_session)
        db_session.flush()

        assert store.has_cursor(db_session) is True
        assert store.pending(db_session).is_empty

    def test_the_cursor_is_its_own_row_and_not_the_announcer_s(self, db_session: Session) -> None:
        """Two channels reading one log must be able to be behind by different
        amounts; one shared cursor would mean turning alerts on for a week
        silenced every digest for that week."""
        from cros.infrastructure.postgres.announcements import (
            CURSOR_FLAG as ANNOUNCE_FLAG,
        )

        _start_at_now(db_session)

        assert CURSOR_FLAG != ANNOUNCE_FLAG
        assert flag_store.get(db_session, CURSOR_FLAG) is not None
        assert flag_store.get(db_session, ANNOUNCE_FLAG) is None

    def test_an_event_whose_campaign_is_gone_does_not_block_the_ones_behind_it(
        self, db_session: Session
    ) -> None:
        """Otherwise one purged campaign stops every alert after it, for ever."""
        after_the_history = _start_at_now(db_session)
        store = CampaignAlertStore()
        purged = _campaign(db_session, title="Deleted later", source="site:whop")
        # Past the cursor, not at a constant - the last one left in this file,
        # and it failed exactly as the note on NOW says it would: behind a
        # cursor this database's own leftovers had already pushed forward, the
        # event is not news and there is no ``last_event`` to advance to.
        _parsed(db_session, purged, spec=_spec(), at=after_the_history)
        db_session.delete(db_session.get(Campaign, purged))
        db_session.flush()

        batch = store.pending(db_session)

        # Nothing to say about it, and the cursor still knows where to move to.
        assert batch.alerts == ()
        assert batch.last_event is not None


class TestTheCampaignNobodyHasPaidToRead:
    """A sweep brings in twenty-five campaigns and parses none of them.

    Before this, none of them reached the phone at all: the channel read only
    ``CAMPAIGN_PARSED``, and under the operator's standing rule a parse is a
    human's dispatch - so a swept campaign sat in the database until somebody
    opened a terminal. The point of this deployment is that they do not have to.
    """

    def test_a_swept_campaign_reaches_the_phone_before_anyone_pays_to_read_it(
        self, db_session: Session
    ) -> None:
        _start_at_now(db_session)
        campaign_id = _campaign(
            db_session,
            title="Brand X clips",
            source="listing:contentrewards.com",
            site_name="ContentRewards",
        )
        _discovered(db_session, campaign_id)

        alert = CampaignAlertStore().pending(db_session).alerts[0]

        assert alert.campaign_id == campaign_id
        assert alert.parsed is False
        # Nothing was attempted, so nothing failed and nothing needs re-reading.
        assert alert.needs_review is False
        assert alert.summary is None

    def test_the_listing_s_own_figures_travel_with_it(self, db_session: Session) -> None:
        """What makes one of twenty-five worth paying to parse."""
        _start_at_now(db_session)
        campaign_id = _campaign(
            db_session,
            title="Brand X clips",
            source="listing:contentrewards.com",
            site_name="ContentRewards",
            listing_facts=[["rate per 1k", "$1.50"], ["left", "$4,200"]],
        )
        _discovered(db_session, campaign_id)

        alert = CampaignAlertStore().pending(db_session).alerts[0]

        assert alert.listing_facts == (("rate per 1k", "$1.50"), ("left", "$4,200"))

    def test_nothing_but_the_listing_prefix_is_read_as_a_listing_claim(
        self, db_session: Session
    ) -> None:
        """``extra`` also carries trust, the site id and the content hash.

        Any of those on the card would read as something the board said about
        the campaign, which is exactly the confusion the prefix exists to stop.
        """
        _start_at_now(db_session)
        campaign_id = _campaign(
            db_session,
            title="Brand X clips",
            source="listing:contentrewards.com",
            site_name="ContentRewards",
            site="contentrewards",
            content_sha256="deadbeef",
            listing_facts=[["rate per 1k", "$1.50"]],
        )
        _discovered(db_session, campaign_id)

        alert = CampaignAlertStore().pending(db_session).alerts[0]

        assert alert.listing_facts == (("rate per 1k", "$1.50"),)

    def test_the_campaigns_already_swept_still_show_their_figures(
        self, db_session: Session
    ) -> None:
        """The rows in this database were written in the old shape.

        Twenty-five campaigns came in under ``listing.<label>`` keys before
        2026-09-21, and they are the ones the operator is looking at this week.
        They are read as they come - their order was lost to ``jsonb`` and
        nothing can recover it - but losing the figures entirely would be a
        silent regression on exactly the campaigns this feature is for.
        """
        _start_at_now(db_session)
        campaign_id = _campaign(
            db_session,
            title="Swept before the change",
            source="listing:contentrewards.com",
            **{"listing.rate per 1k": "$1.50"},
        )
        _discovered(db_session, campaign_id)

        alert = CampaignAlertStore().pending(db_session).alerts[0]

        assert alert.listing_facts == (("rate per 1k", "$1.50"),)

    def test_a_parse_that_failed_is_not_mistaken_for_one_nobody_ran(
        self, db_session: Session
    ) -> None:
        """The distinction the whole change turns on.

        Both campaigns have no ``RulesSpec``. One was read and not understood -
        the loudest thing this channel says - and the other has simply not been
        read. Only the event tells them apart, and reading "no spec" as either
        one mislabels the other on a phone.
        """
        _start_at_now(db_session)
        unread = _campaign(db_session, title="Never read", source="listing:contentrewards.com")
        _discovered(db_session, unread)
        failed = _campaign(db_session, title="Unreadable", source="email")
        _parsed(db_session, failed, spec=None)

        alerts = {a.campaign_id: a for a in CampaignAlertStore().pending(db_session).alerts}

        assert alerts[unread].parsed is False
        assert alerts[unread].needs_review is False
        assert alerts[failed].parsed is True
        assert alerts[failed].needs_review is True

    def test_found_and_read_inside_one_pass_is_one_card_and_it_is_the_read_one(
        self, db_session: Session
    ) -> None:
        """Two moments a person lives through, not two messages for one moment.

        The two-card shape is deliberate when the parse happens hours later.
        Both events in one batch means the operator never saw the first, and
        the parsed card supersedes it - it carries the brief's own terms, which
        the listing's claims were only ever standing in for.
        """
        _start_at_now(db_session)
        campaign_id = _campaign(
            db_session, title="Found then read", source="listing:contentrewards.com"
        )
        _discovered(db_session, campaign_id)
        _parsed(db_session, campaign_id, spec=_spec())

        batch = CampaignAlertStore().pending(db_session)

        assert [a.campaign_id for a in batch.alerts] == [campaign_id]
        assert batch.alerts[0].parsed is True
        assert batch.alerts[0].rate == Decimal("2")

    def test_dead_history_does_not_cost_a_pass_that_buzzes_nobody(
        self, db_session: Session
    ) -> None:
        """Measured on the real database, 2026-09-21.

        Eighty-eight events from one purged sweep sat in front of fifty-two
        live campaigns. Reading a fixed eight *events* per pass meant eleven
        ticks that sent nothing before the first real card. A pass is a pass's
        worth of cards; the empty rows are walked past inside it.
        """
        _start_at_now(db_session)
        for _ in range(12):
            purged = _campaign(db_session, title="Purged", source="listing:contentrewards.com")
            _discovered(db_session, purged)
            db_session.delete(db_session.get(Campaign, purged))
            db_session.flush()
        alive = _campaign(db_session, title="Still here", source="listing:contentrewards.com")
        _discovered(db_session, alive)

        batch = CampaignAlertStore().pending(db_session, limit=8)

        assert [a.campaign_id for a in batch.alerts] == [alive]

    def test_a_pass_stops_at_the_ceiling_rather_than_walking_the_log(
        self, db_session: Session
    ) -> None:
        """And having stopped, it still leaves the cursor further along.

        The guard is against one tick turning into a table scan, not against
        making progress: the events read are passed for good, so the tick after
        it starts where this one stopped and the campaign behind them arrives a
        few minutes later instead of never.
        """
        _start_at_now(db_session)
        for _ in range(12):
            purged = _campaign(db_session, title="Purged", source="listing:contentrewards.com")
            _discovered(db_session, purged)
            db_session.delete(db_session.get(Campaign, purged))
            db_session.flush()
        alive = _campaign(db_session, title="Behind the wall", source="listing:contentrewards.com")
        _discovered(db_session, alive)

        store = CampaignAlertStore()
        passes = 0
        sent: list[uuid.UUID] = []
        with mock.patch.object(campaign_alerts_module, "SCAN_CEILING", 4):
            while not sent and passes < 10:
                batch = store.pending(db_session, limit=1)
                assert batch.last_event is not None, "a bounded pass still has to advance"
                sent.extend(a.campaign_id for a in batch.alerts)
                store.advance_past(db_session, batch)
                db_session.flush()
                passes += 1

        assert sent == [alive]
        # Four events a pass, thirteen events: it took more than one, which is
        # the ceiling doing its job, and it finished, which is the cursor doing
        # its job. Unbounded, the same log is one pass - the test below.
        assert passes > 1

    def test_without_the_ceiling_the_same_wall_is_one_pass(self, db_session: Session) -> None:
        _start_at_now(db_session)
        for _ in range(12):
            purged = _campaign(db_session, title="Purged", source="listing:contentrewards.com")
            _discovered(db_session, purged)
            db_session.delete(db_session.get(Campaign, purged))
            db_session.flush()
        alive = _campaign(db_session, title="Behind the wall", source="listing:contentrewards.com")
        _discovered(db_session, alive)

        batch = CampaignAlertStore().pending(db_session, limit=1)

        assert [a.campaign_id for a in batch.alerts] == [alive]

    def test_the_number_waiting_counts_campaigns_and_not_dead_rows(
        self, db_session: Session
    ) -> None:
        """A human reads this number to decide whether to wait for more.

        Told "twelve more waiting" when every one of the twelve is a purged
        row, they wait for messages that are never coming. Three events about
        one campaign are also one more message, not three.
        """
        _start_at_now(db_session)
        first = _campaign(db_session, title="First", source="listing:contentrewards.com")
        _discovered(db_session, first)
        behind = _campaign(db_session, title="Behind", source="listing:contentrewards.com")
        _discovered(db_session, behind)
        # The same campaign again - one more card, not two.
        _parsed(db_session, behind, spec=_spec())
        purged = _campaign(db_session, title="Purged", source="listing:contentrewards.com")
        _discovered(db_session, purged)
        db_session.delete(db_session.get(Campaign, purged))
        db_session.flush()

        batch = CampaignAlertStore().pending(db_session, limit=1)

        assert [a.campaign_id for a in batch.alerts] == [first]
        assert batch.overflow == 1

    def test_nothing_behind_the_batch_is_nothing_waiting(self, db_session: Session) -> None:
        _start_at_now(db_session)
        campaign_id = _campaign(db_session, title="Only one", source="listing:contentrewards.com")
        _discovered(db_session, campaign_id)

        assert CampaignAlertStore().pending(db_session, limit=8).overflow == 0

    def test_switching_alerts_on_skips_the_campaigns_already_swept(
        self, db_session: Session
    ) -> None:
        """The cursor has to know about discovery too.

        ``start_from_now`` used to look only at parses. With discovery alerting,
        a cursor placed at the last parse would sit *behind* every campaign a
        sweep has ever found - and turning the channel on would replay
        thousands of them, eight at a time, for hours.
        """
        store = CampaignAlertStore()
        campaign_id = _campaign(
            db_session, title="Swept last week", source="listing:contentrewards.com"
        )
        _discovered(db_session, campaign_id)

        store.start_from_now(db_session)
        db_session.flush()

        assert store.pending(db_session).is_empty
