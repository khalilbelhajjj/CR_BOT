"""Schema and audit-log integration tests (SPEC 12, SPEC 13, SPEC 35).

Requires a migrated PostgreSQL at ``CROS_TEST_DATABASE_URL``.

The centrepiece is ``TestAppendOnlyEvents``. SPEC 13 says the audit log is
append-only; these tests prove the *database* refuses mutation, so the
guarantee does not depend on every future code path remembering to behave.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError, InternalError, ProgrammingError
from sqlalchemy.orm import Session

from cros.core.clock import FrozenClock
from cros.core.domain.enums import ActorKind, CampaignState
from cros.core.domain.events import Actor, EntityType, EventType
from cros.infrastructure.postgres.audit import AuditLog
from cros.infrastructure.postgres.models import ALL_MODELS, Campaign, Event

pytestmark = pytest.mark.integration


class TestSchema:
    def test_every_model_has_a_table(self, db_engine) -> None:
        """Alembic is the only schema source; the ORM must match what it built."""
        existing = set(inspect(db_engine).get_table_names())
        missing = {m.__tablename__ for m in ALL_MODELS} - existing
        assert not missing, f"tables declared by the ORM but absent from the database: {missing}"

    def test_table_count(self, db_engine) -> None:
        """25 domain tables: 15 from SPEC 12, 5 from the V7 corrections,
        ``campaign_scores`` from M2, ``ethical_clearances`` - the one row that
        records a human releasing a deterministic finding, which SPEC 5.3
        allowed for and nothing implemented - the two the consent layer added on
        2026-09-01, ``fetch_grants`` and ``crawl_plans``, which are what makes
        reading a platform's own listing a record rather than a setting - and
        ``campaign_external_rulesets`` from 2026-10-04, which holds the one thing
        about a governing document that cannot be re-derived from the brief:
        whether anybody has read it.

        The number is here to be edited on purpose. A table arriving without
        somebody deciding it should is the thing this assertion catches."""
        assert len(ALL_MODELS) == 25

    def test_alembic_version_is_stamped(self, db_session: Session) -> None:
        version = db_session.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        assert version

    def test_timestamps_are_timezone_aware(self, db_session: Session) -> None:
        """A column that lost its offset silently shifts every deadline.

        Asked of ``information_schema`` rather than of SQLAlchemy's reflected
        type: ``str()`` on a reflected type renders without a dialect and drops
        "WITH TIME ZONE", which would make this test pass on a naive column.
        """
        naive = (
            db_session.execute(
                text(
                    "SELECT table_name || '.' || column_name "
                    "FROM information_schema.columns "
                    "WHERE table_schema = 'public' "
                    "AND data_type LIKE 'timestamp%' "
                    "AND data_type <> 'timestamp with time zone'"
                )
            )
            .scalars()
            .all()
        )
        assert not naive, f"columns are not timestamptz: {naive}"

    def test_all_models_are_reflected(self, db_engine) -> None:
        """Sanity check that the inspector sees the migrated schema."""
        assert set(inspect(db_engine).get_table_names()) >= {m.__tablename__ for m in ALL_MODELS}

    def test_state_check_constraint_rejects_unknown_states(self, db_session: Session) -> None:
        """The database refuses a state the domain does not define.

        The CHECK constraints are generated from the same StrEnum the domain
        uses, so schema and code cannot drift apart unnoticed.
        """
        with pytest.raises((ProgrammingError, InternalError, Exception)), db_session.begin_nested():
            db_session.execute(
                text(
                    "INSERT INTO campaigns (id, source, external_id, title, raw_brief, "
                    "content_hash, state, discovered_at) VALUES "
                    "(gen_random_uuid(), 's', 'e', 't', 'b', 'h', 'NOT_A_REAL_STATE', now())"
                )
            )

    def test_cost_requires_attribution(self, db_session: Session) -> None:
        """SPEC 34: an unattributable cost breaks every profit calculation."""
        with pytest.raises(DBAPIError), db_session.begin_nested():
            db_session.execute(
                text(
                    "INSERT INTO costs (id, provider, category, amount_actual, currency, "
                    "units, idempotency_key, incurred_at) VALUES "
                    "(gen_random_uuid(), 'p', 'LLM', 1.0, 'USD', '{}'::jsonb, 'k1', now())"
                )
            )

    def test_cost_requires_an_amount(self, db_session: Session) -> None:
        with pytest.raises(DBAPIError), db_session.begin_nested():
            db_session.execute(
                text(
                    "INSERT INTO costs (id, provider, category, currency, units, "
                    "idempotency_key, campaign_id, incurred_at) VALUES "
                    "(gen_random_uuid(), 'p', 'LLM', 'USD', '{}'::jsonb, 'k2', "
                    "gen_random_uuid(), now())"
                )
            )


class TestAppendOnlyEvents:
    """SPEC 13 - immutability enforced by the database, not by convention."""

    def _insert_event(self, session: Session) -> Event:
        audit = AuditLog(
            clock=FrozenClock(__import__("datetime").datetime.now(__import__("datetime").UTC))
        )
        event = audit.record(
            session,
            event_type=EventType.SYSTEM_STARTED,
            entity_type=EntityType.SYSTEM,
            entity_id=None,
            actor=Actor(ActorKind.SYSTEM, "test"),
            reason="probe",
        )
        session.flush()
        return event

    def test_insert_is_allowed(self, db_session: Session) -> None:
        event = self._insert_event(db_session)
        assert event.id is not None

    def test_update_is_refused_by_the_database(self, db_session: Session) -> None:
        event = self._insert_event(db_session)
        with pytest.raises(Exception, match="append-only"), db_session.begin_nested():
            db_session.execute(
                text("UPDATE events SET reason = 'tampered' WHERE id = :id"),
                {"id": event.id},
            )

    def test_delete_is_refused_by_the_database(self, db_session: Session) -> None:
        event = self._insert_event(db_session)
        with pytest.raises(Exception, match="append-only"), db_session.begin_nested():
            db_session.execute(text("DELETE FROM events WHERE id = :id"), {"id": event.id})

    def test_truncate_is_refused(self, db_session: Session) -> None:
        """TRUNCATE fires no row-level trigger and would erase the whole log."""
        with pytest.raises(Exception, match="append-only"), db_session.begin_nested():
            db_session.execute(text("TRUNCATE events"))

    def test_payload_carries_input_decision_output(self, db_session: Session) -> None:
        """SPEC 13: WHAT / WHO / WHEN / WHY / INPUT / DECISION / OUTPUT."""
        audit = AuditLog()
        event = audit.record(
            db_session,
            event_type=EventType.ETHICAL_REVIEWED,
            entity_type=EntityType.CAMPAIGN,
            entity_id=uuid.uuid4(),
            actor=Actor.llm("fake-model-v1"),
            reason="Gambling keyword matched",
            input_={"title": "Casino promo"},
            decision={"verdict": "REJECT"},
            output={"rule": "denylist:gambling"},
            policy_version="ethical-v1",
        )
        db_session.flush()

        assert set(event.payload) == {"input", "decision", "output"}
        assert event.payload["decision"]["verdict"] == "REJECT"
        assert event.actor == "LLM:fake-model-v1"
        assert event.reason
        assert event.occurred_at is not None
        assert event.policy_version == "ethical-v1"

    def test_secrets_are_redacted_before_persistence(self, db_session: Session) -> None:
        """The audit log is exported into dispute files; a token in it leaves."""
        audit = AuditLog()
        event = audit.record(
            db_session,
            event_type=EventType.PUBLISH_FAILED,
            entity_type=EntityType.POST,
            entity_id=uuid.uuid4(),
            actor=Actor.system("publisher"),
            reason="Provider rejected the request",
            output={
                "authorization": "Bearer abcdefghijklmnopqrstuvwx",
                "body": "401 for key sk-live-abcdefghijklmnopqrs",
            },
        )
        db_session.flush()

        rendered = str(event.payload)
        assert "abcdefghijklmnopqrstuvwx" not in rendered
        assert "sk-live-abcdefghijklmnopqrs" not in rendered


class TestUniqueConstraints:
    def test_content_hash_dedup_is_enforced_by_the_database(self, db_session: Session) -> None:
        """V7 #8: two workers discovering the same brief cannot both win."""
        from datetime import UTC, datetime

        shared_hash = "a" * 64
        # Inside a savepoint: the constraint violation aborts the transaction,
        # and without one the session fixture's rollback would warn about an
        # already-deassociated transaction.
        with pytest.raises(DBAPIError), db_session.begin_nested():
            for index in range(2):
                db_session.add(
                    Campaign(
                        source="manual",
                        external_id=f"ext-{index}",
                        title=f"Campaign {index}",
                        raw_brief="same brief",
                        content_hash=shared_hash,
                        state=CampaignState.DISCOVERED.value,
                        discovered_at=datetime.now(UTC),
                    )
                )
            db_session.flush()
