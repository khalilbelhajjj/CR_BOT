"""The acquired state of an external ruleset, against a real database.

Three things can only be asserted here, and each one is a way the table could
quietly grant approval on rules nobody read:

* **a re-detect must not regress a state.** The detector only ever produces
  REFERENCED or UNSUPPORTED, and writing either over a PARSED row would un-read
  a document whose constraints are already load-bearing in a score.
* **a re-detect must not delete.** A re-fetch rewrites ``raw_brief``, and a brief
  that no longer names its Google Doc has not stopped being governed by it.
  Dropping the row would take RULE COVERAGE from 0 to 100 on the strength of a
  scrape.
* **the unique constraint is the database's job.** Two rows for one document
  would mean two answers to "has it been read", and the merge would take
  whichever the query ordered first.

The pure fold is in ``tests/unit/test_external_rules_merge.py``; the board's
reading of it is in ``test_board.py``.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cros.core.domain.rules_spec import PayoutTerms, RulesSpec
from cros.core.scoring.models import ExternalRuleset, RulesetKind, RulesetState
from cros.infrastructure.postgres.external_rulesets import (
    DETECTABLE_STATES,
    external_ruleset_store,
)
from cros.infrastructure.postgres.models import Campaign, CampaignExternalRuleset

pytestmark = pytest.mark.integration

NOW = datetime.now(UTC)
LATER = NOW + timedelta(hours=1)


def _campaign(session: Session, *, brief: str = "a brief") -> uuid.UUID:
    row = Campaign(
        source="listing:contentrewards.com",
        external_id=f"ext-{uuid.uuid4().hex[:12]}",
        title="a campaign",
        url=f"https://example.test/{uuid.uuid4().hex[:8]}",
        raw_brief=brief,
        content_hash=uuid.uuid4().hex * 2,
        state="REVIEW_REQUIRED",
        discovered_at=NOW - timedelta(hours=2),
        state_changed_at=NOW - timedelta(hours=1),
        extra={},
    )
    session.add(row)
    session.flush()
    return row.id


def _detected(
    source_id: str = "rs_000000000001",
    *,
    label: str = "Google Docs",
    kind: RulesetKind = RulesetKind.DOC,
    state: RulesetState = RulesetState.REFERENCED,
    detected_by: str = "reference_materials_block",
) -> ExternalRuleset:
    return ExternalRuleset(
        source_id=source_id,
        label=label,
        kind=kind,
        state=state,
        mandatory=True,
        detected_by=detected_by,
    )


def _row(session: Session, campaign_id: uuid.UUID, source_id: str) -> CampaignExternalRuleset:
    row = session.execute(
        select(CampaignExternalRuleset).where(
            CampaignExternalRuleset.campaign_id == campaign_id,
            CampaignExternalRuleset.source_id == source_id,
        )
    ).scalar_one()
    return row


# =============================================================================
# Writing what the detector found
# =============================================================================


def test_a_first_sync_inserts_and_dates_every_clock_from_the_same_instant(
    db_session: Session,
) -> None:
    campaign_id = _campaign(db_session)

    inserted, refreshed = external_ruleset_store.sync(
        db_session, campaign_id=campaign_id, detected=[_detected()], now=NOW
    )
    db_session.flush()

    assert (inserted, refreshed) == (1, 0)
    row = _row(db_session, campaign_id, "rs_000000000001")
    assert row.state == RulesetState.REFERENCED.value
    assert row.first_seen_at == row.last_seen_at == row.state_changed_at
    # Nobody has read it, and that is NULL rather than an empty payload.
    assert row.spec_delta is None


def test_a_second_sync_refreshes_rather_than_duplicating(db_session: Session) -> None:
    campaign_id = _campaign(db_session)
    external_ruleset_store.sync(
        db_session, campaign_id=campaign_id, detected=[_detected()], now=NOW
    )
    db_session.flush()

    inserted, refreshed = external_ruleset_store.sync(
        db_session, campaign_id=campaign_id, detected=[_detected(label="Google Drive")], now=LATER
    )
    db_session.flush()

    assert (inserted, refreshed) == (0, 1)
    row = _row(db_session, campaign_id, "rs_000000000001")
    # The detector's own description wins - a re-fetched brief is a better
    # description than a stored one.
    assert row.label == "Google Drive"
    assert row.last_seen_at == LATER
    assert row.first_seen_at == NOW


def test_a_re_detect_never_un_reads_a_document(db_session: Session) -> None:
    """Rule 1, and the whole reason the table is not a cache of the detector.

    The detector produces REFERENCED on every pass. Letting that win would reset
    a PARSED document to unread each time the board was refreshed, and RULE
    COVERAGE would never stay at 100 for longer than one page load.
    """
    campaign_id = _campaign(db_session)
    external_ruleset_store.sync(
        db_session, campaign_id=campaign_id, detected=[_detected()], now=NOW
    )
    db_session.flush()
    external_ruleset_store.record_state(
        db_session,
        campaign_id=campaign_id,
        source_id="rs_000000000001",
        state=RulesetState.PARSED,
        now=NOW,
        spec_delta=RulesSpec(payout=PayoutTerms(model_type="PER_THOUSAND_VIEWS", rate="2.00")),
    )
    db_session.flush()

    external_ruleset_store.sync(
        db_session, campaign_id=campaign_id, detected=[_detected()], now=LATER
    )
    db_session.flush()

    row = _row(db_session, campaign_id, "rs_000000000001")
    assert row.state == RulesetState.PARSED.value
    assert row.state_changed_at == NOW
    assert row.spec_delta is not None


def test_the_rule_is_a_set_membership_so_unreachable_is_not_overwritten_either(
    db_session: Session,
) -> None:
    """``UNREACHABLE`` is not covering and is not detectable either.

    Expressed as "is this one of the two states a detector can produce" rather
    than "is this PARSED", so a sixth state cannot inherit the wrong half of the
    rule by being neither.
    """
    assert RulesetState.UNREACHABLE not in DETECTABLE_STATES

    campaign_id = _campaign(db_session)
    external_ruleset_store.sync(
        db_session, campaign_id=campaign_id, detected=[_detected()], now=NOW
    )
    db_session.flush()
    external_ruleset_store.record_state(
        db_session,
        campaign_id=campaign_id,
        source_id="rs_000000000001",
        state=RulesetState.UNREACHABLE,
        now=NOW,
        error="403 from docs.google.com",
    )
    db_session.flush()

    external_ruleset_store.sync(
        db_session, campaign_id=campaign_id, detected=[_detected()], now=LATER
    )
    db_session.flush()

    row = _row(db_session, campaign_id, "rs_000000000001")
    assert row.state == RulesetState.UNREACHABLE.value
    assert row.last_error == "403 from docs.google.com"


def test_a_ruleset_the_detector_stopped_finding_is_kept(db_session: Session) -> None:
    """Rule 2. A scrape may not raise coverage.

    The row stays, its ``last_seen_at`` stops moving, and that gap is the evidence
    a person reads. Nothing in this store deletes.
    """
    campaign_id = _campaign(db_session)
    external_ruleset_store.sync(
        db_session, campaign_id=campaign_id, detected=[_detected()], now=NOW
    )
    db_session.flush()

    inserted, refreshed = external_ruleset_store.sync(
        db_session, campaign_id=campaign_id, detected=[], now=LATER
    )
    db_session.flush()

    assert (inserted, refreshed) == (0, 0)
    row = _row(db_session, campaign_id, "rs_000000000001")
    assert row.last_seen_at == NOW
    assert external_ruleset_store.for_campaign(db_session, campaign_id) != {}


def test_a_document_that_turns_out_to_be_a_chat_stops_looking_fetchable(
    db_session: Session,
) -> None:
    """The one case needing judgement, and it lives in the writer.

    There is no document behind an invitation, so leaving it REFERENCED would
    park it in the reader's queue for ever waiting on a fetch that cannot help.
    """
    campaign_id = _campaign(db_session)
    external_ruleset_store.sync(
        db_session, campaign_id=campaign_id, detected=[_detected()], now=NOW
    )
    db_session.flush()

    external_ruleset_store.sync(
        db_session,
        campaign_id=campaign_id,
        detected=[_detected(kind=RulesetKind.CHAT, state=RulesetState.UNSUPPORTED)],
        now=LATER,
    )
    db_session.flush()

    row = _row(db_session, campaign_id, "rs_000000000001")
    assert row.kind == RulesetKind.CHAT.value
    assert row.state == RulesetState.UNSUPPORTED.value
    assert row.state_changed_at == LATER
    assert external_ruleset_store.unread(db_session) == ()


def test_two_rows_for_one_document_are_refused_by_the_database(
    db_session: Session,
) -> None:
    """Not by the store. A second writer bypassing ``sync`` must still fail.

    Inside a savepoint, because the failed INSERT aborts the transaction the
    session fixture rolls back - and a test that leaves the connection in that
    state makes the *next* test's teardown warn instead of this one's.
    """
    campaign_id = _campaign(db_session)
    with pytest.raises(IntegrityError), db_session.begin_nested():
        for _ in range(2):
            db_session.add(
                CampaignExternalRuleset(
                    campaign_id=campaign_id,
                    source_id="rs_000000000001",
                    label="Google Docs",
                    kind=RulesetKind.DOC.value,
                    state=RulesetState.REFERENCED.value,
                    mandatory=True,
                    detected_by="reference_materials_block",
                    first_seen_at=NOW,
                    last_seen_at=NOW,
                    state_changed_at=NOW,
                )
            )
        db_session.flush()


# =============================================================================
# Reading it back
# =============================================================================


def test_a_parsed_spec_delta_round_trips_through_the_column(db_session: Session) -> None:
    """Validated on the way out, not trusted - like ``CampaignRulesStore.spec_of``."""
    campaign_id = _campaign(db_session)
    external_ruleset_store.sync(
        db_session, campaign_id=campaign_id, detected=[_detected()], now=NOW
    )
    db_session.flush()
    external_ruleset_store.record_state(
        db_session,
        campaign_id=campaign_id,
        source_id="rs_000000000001",
        state=RulesetState.PARSED,
        now=NOW,
        spec_delta=RulesSpec(payout=PayoutTerms(model_type="PER_THOUSAND_VIEWS", rate="2.50")),
    )
    db_session.flush()

    stored = external_ruleset_store.for_campaign(db_session, campaign_id)
    ruleset = stored["rs_000000000001"]
    assert ruleset.state is RulesetState.PARSED
    assert ruleset.spec_delta is not None
    assert str(ruleset.spec_delta.payout.rate) == "2.50"
    assert ruleset.covers is True


def test_a_document_read_that_imposed_nothing_is_a_payload_not_a_null(
    db_session: Session,
) -> None:
    """The asymmetry is deliberate.

    "We read it and it imposed nothing" is a real finding and raises coverage;
    NULL is reserved for "nobody has read it". They must stay distinguishable.
    """
    campaign_id = _campaign(db_session)
    external_ruleset_store.sync(
        db_session, campaign_id=campaign_id, detected=[_detected()], now=NOW
    )
    db_session.flush()
    external_ruleset_store.record_state(
        db_session,
        campaign_id=campaign_id,
        source_id="rs_000000000001",
        state=RulesetState.PARSED,
        now=NOW,
        spec_delta=RulesSpec(),
    )
    db_session.flush()

    row = _row(db_session, campaign_id, "rs_000000000001")
    assert row.spec_delta is not None
    assert (
        external_ruleset_store.for_campaign(db_session, campaign_id)["rs_000000000001"].covers
        is True
    )


def test_the_overlay_reads_a_whole_page_in_one_query(db_session: Session) -> None:
    """And a campaign with nothing on file is absent rather than empty.

    The caller merges against ``{}`` either way, and an absent key cannot be
    mistaken for a campaign whose rulesets have all been read.
    """
    with_rules = _campaign(db_session)
    without = _campaign(db_session)
    external_ruleset_store.sync(db_session, campaign_id=with_rules, detected=[_detected()], now=NOW)
    db_session.flush()

    overlay = external_ruleset_store.overlay(db_session, [with_rules, without])

    assert set(overlay) == {with_rules}
    assert set(overlay[with_rules]) == {"rs_000000000001"}
    assert external_ruleset_store.overlay(db_session, []) == {}


def test_the_readers_queue_is_oldest_first_and_excludes_what_a_fetch_cannot_help(
    db_session: Session,
) -> None:
    older = _campaign(db_session)
    newer = _campaign(db_session)
    chat = _campaign(db_session)
    external_ruleset_store.sync(db_session, campaign_id=older, detected=[_detected()], now=NOW)
    external_ruleset_store.sync(db_session, campaign_id=newer, detected=[_detected()], now=LATER)
    external_ruleset_store.sync(
        db_session,
        campaign_id=chat,
        detected=[_detected(kind=RulesetKind.CHAT, state=RulesetState.UNSUPPORTED)],
        now=NOW,
    )
    db_session.flush()

    queued = external_ruleset_store.unread(db_session)

    assert [row.campaign_id for row in queued] == [older, newer]
    assert chat not in [row.campaign_id for row in queued]


def test_advancing_a_ruleset_nobody_detected_does_nothing_rather_than_inventing_one(
    db_session: Session,
) -> None:
    """A fetcher that created its own row would be a second writer of a table
    whose whole point is one answer per document."""
    campaign_id = _campaign(db_session)
    assert (
        external_ruleset_store.record_state(
            db_session,
            campaign_id=campaign_id,
            source_id="rs_never_seen",
            state=RulesetState.PARSED,
            now=NOW,
        )
        is None
    )
