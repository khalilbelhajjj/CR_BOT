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
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy.orm import Session

from cros.core.domain.enums import CampaignState
from cros.core.domain.events import Actor, EntityType, EventType
from cros.core.domain.rules_spec import (
    AudienceRequirements,
    PayoutModel,
    PayoutTerms,
    RulesSpec,
)
from cros.core.ports.brief_parser import ParseResult
from cros.infrastructure.postgres.audit import audit_log
from cros.infrastructure.postgres.campaign_alerts import (
    CURSOR_FLAG,
    CampaignAlertStore,
)
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.flags import flag_store
from cros.infrastructure.postgres.models import Campaign

pytestmark = pytest.mark.integration

NOW = datetime(2026, 9, 18, 12, 0, tzinfo=UTC)


def _campaign(session: Session, *, title: str, source: str, **extra: str) -> uuid.UUID:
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
    at: datetime = NOW,
) -> None:
    """The two writes ``parse_campaign`` makes: the spec, then the event."""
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


def _start_at_now(session: Session) -> None:
    """Put the cursor past everything already on file, as a first run does."""
    CampaignAlertStore().start_from_now(session)
    session.flush()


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
        _start_at_now(db_session)
        store = CampaignAlertStore()
        same_instant = datetime(2026, 9, 18, 13, 0, tzinfo=UTC)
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
        _start_at_now(db_session)
        store = CampaignAlertStore()
        purged = _campaign(db_session, title="Deleted later", source="site:whop")
        _parsed(db_session, purged, spec=_spec(), at=datetime(2026, 9, 18, 13, 0, tzinfo=UTC))
        db_session.delete(db_session.get(Campaign, purged))
        db_session.flush()

        batch = store.pending(db_session)

        # Nothing to say about it, and the cursor still knows where to move to.
        assert batch.alerts == ()
        assert batch.last_event is not None
