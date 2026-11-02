"""The content pipeline end to end (SPEC 22, SPEC 23).

Unit tests already prove the detector ranks correctly and the fetcher refuses
what it should. What only a real database shows is that the steps *compose*:
that an asset walks its states in order, that every step leaves an event
explaining itself, that the caches genuinely prevent a second payment, and that
a duplicate video is recognised before anything is stored twice.

The property worth stating up front, because it is what M3 is for: a video the
operator pastes reaches ``INDEXED`` with a ranked queue of spans and an audit
trail that says how each one was scored - with no model call anywhere in the
walk. Transcription is a provider; ranking is arithmetic.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from cros.core.domain.enums import AssetState, CostCategory
from cros.core.domain.events import EventType
from cros.core.domain.rules_spec import ContentConstraints, RulesSpec
from cros.core.errors import CrosError, ProviderError, ProviderUnavailableError
from cros.core.policies import load_content_policy
from cros.core.ports.brief_parser import ParseResult
from cros.core.ports.media_fetch import FetchRequest
from cros.core.ports.transcription import TranscriptSegment
from cros.infrastructure.fakes import (
    FakeMediaFetcher,
    FakeTranscriptionClient,
    InMemoryStorage,
)
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.assets import asset_store
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.models import (
    Asset,
    Campaign,
    Cost,
    Event,
    Moment,
    Transcript,
)
from cros.infrastructure.postgres.moments import moment_store
from cros.infrastructure.workers import asset_tasks, guards, pipeline

pytestmark = pytest.mark.integration

URL = "https://media.example.com/talk.mp4"
PAYLOAD = b"\x00\x00\x00 ftypmp42" + b"fake video payload" * 100

SPEECH = (
    "Welcome back to the show.",
    "Today we are talking about focus.",
    "Most people think focus is about willpower.",
    "It is not about willpower at all.",
    "It is about removing what interrupts you.",
    "Let me give you a concrete example.",
    "Last year I turned off every notification.",
    "The first week of that was awful.",
    "By the third week I got far more done.",
    "That is the entire trick.",
)


def _segments(confidence: float | None = 0.92) -> tuple[TranscriptSegment, ...]:
    segments = []
    cursor = 0.0
    for index, text in enumerate(SPEECH):
        segments.append(TranscriptSegment(cursor, cursor + 4.0, text, confidence))
        cursor += 4.0 + (0.5 if index % 3 == 2 else 0.05)
    return tuple(segments)


# =============================================================================
# Wiring
# =============================================================================


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def wired(
    db_engine: Engine,
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[InMemoryStorage, FakeMediaFetcher, FakeTranscriptionClient]]:
    """Point ``session_scope`` at the test database and wire the fakes.

    The pipeline manages its own transactions, so it cannot run inside the
    rollback-per-test session other integration tests use. It commits for real
    and the ``cleanup`` fixture removes what it made.
    """
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)
    guards.set_kill_switch(PostgresKillSwitch(session_factory=factory))

    storage = InMemoryStorage()
    fetcher = FakeMediaFetcher().register(URL, PAYLOAD)
    transcriber = FakeTranscriptionClient(segments=_segments())
    asset_tasks.configure_content(storage=storage, fetcher=fetcher, transcriber=transcriber)

    yield storage, fetcher, transcriber

    guards.set_kill_switch(None)
    asset_tasks.reset_content()


@pytest.fixture
def cleanup(factory: sessionmaker[Session]) -> Iterator[list[uuid.UUID]]:
    """Remove the assets a test created.

    Costs go first: ``costs.asset_id`` is ``ON DELETE SET NULL`` while
    ``ck_costs_has_attribution`` requires at least one attribution, so deleting
    an asset that spent money fails unless its costs go too. Transcripts and
    moments cascade. ``events`` rows stay - the table is append-only by trigger,
    which is the point of it.
    """
    created: list[uuid.UUID] = []
    yield created

    session = factory()
    try:
        if created:
            session.execute(delete(Cost).where(Cost.asset_id.in_(created)))
            session.execute(delete(Asset).where(Asset.id.in_(created)))
        session.commit()
    finally:
        session.close()


@pytest.fixture
def campaign_with_brief(factory: sessionmaker[Session]) -> Iterator[uuid.UUID]:
    """A campaign whose brief asks for 20-25s clips.

    Its only job is to prove the detector reads the brief rather than the
    policy default - which is the whole reason an asset carries a campaign id.
    """
    session = factory()
    try:
        campaign = Campaign(
            source="test-source",
            external_id=f"ext-{uuid.uuid4().hex[:12]}",
            title="Focus podcast clips",
            raw_brief="Clip our podcast into 20-25 second vertical edits.",
            content_hash=uuid.uuid4().hex,
            state="DISCOVERED",
            discovered_at=datetime.now(UTC),
        )
        session.add(campaign)
        session.flush()
        campaign_rules_store.save(
            session,
            campaign_id=campaign.id,
            result=ParseResult(
                rules=RulesSpec(
                    advertiser="Acme",
                    content=ContentConstraints(
                        min_duration_s=20,
                        max_duration_s=25,
                        required_hashtags=("#focus",),
                    ),
                ),
                parser_version="test-parser-1",
                model_id="test-model",
                content_hash=campaign.content_hash,
            ),
        )
        session.commit()
        campaign_id = campaign.id
    finally:
        session.close()

    yield campaign_id

    session = factory()
    try:
        session.execute(delete(Campaign).where(Campaign.id == campaign_id))
        session.commit()
    finally:
        session.close()


def _register(created: list[uuid.UUID], campaign_id: uuid.UUID | None = None) -> uuid.UUID:
    asset_id = asset_tasks.register_asset(
        media_type="video/mp4", source_url=URL, campaign_id=campaign_id
    )
    created.append(asset_id)
    return asset_id


def _events(factory: sessionmaker[Session], asset_id: uuid.UUID) -> list[Event]:
    session = factory()
    try:
        return list(
            session.execute(
                select(Event)
                .where(Event.entity_id == asset_id)
                .order_by(Event.occurred_at, Event.id)
            )
            .scalars()
            .all()
        )
    finally:
        session.close()


# =============================================================================
# The whole walk
# =============================================================================


@pytest.mark.usefixtures("wired")
def test_an_asset_walks_from_a_link_to_a_ranked_queue_of_moments(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    asset_id = _register(cleanup)

    walk = pipeline.advance_asset(asset_id)

    assert walk.error is None
    assert walk.visited == (
        AssetState.REGISTERED.value,
        AssetState.STORED.value,
        AssetState.TRANSCRIBED.value,
        AssetState.INDEXED.value,
    )

    session = factory()
    try:
        asset = session.get(Asset, asset_id)
        assert asset is not None
        assert asset.state == AssetState.INDEXED.value
        assert asset.storage_key
        assert asset.checksum_sha256
        assert asset.size_bytes == len(PAYLOAD)
        # Learned from the transcript, because nothing has probed the container
        # yet. M4 owns FFmpeg and will measure it properly.
        assert asset.duration_s is not None

        moments = moment_store.for_asset(session, asset_id)
        assert moments
        scores = [row.score for row in moments]
        assert scores == sorted(scores, reverse=True)
        for row in moments:
            assert row.end_s > row.start_s
            assert row.reason
            assert row.detector_version == load_content_policy().detector_version
    finally:
        session.close()


@pytest.mark.usefixtures("wired")
def test_every_step_leaves_an_event_that_explains_itself(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    asset_id = _register(cleanup)
    pipeline.advance_asset(asset_id)

    events = _events(factory, asset_id)
    types = [event.event_type for event in events]

    assert EventType.ASSET_INGESTED.value in types
    assert EventType.ASSET_TRANSCRIBED.value in types
    assert EventType.MOMENT_DETECTED.value in types
    assert all(event.reason for event in events)

    detection = next(e for e in events if e.event_type == EventType.MOMENT_DETECTED.value)
    output = detection.payload["output"]
    assert output["moment_count"] == len(output["moments"])
    assert output["candidates_considered"] >= output["moment_count"]
    # The evidence keeps full precision even where the query surface does not.
    assert all(isinstance(moment["score"], str) for moment in output["moments"])
    assert detection.policy_version


@pytest.mark.usefixtures("wired")
def test_the_brief_s_length_binds_the_montage_not_each_strong_moment(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID], campaign_with_brief: uuid.UUID
) -> None:
    asset_id = _register(cleanup, campaign_id=campaign_with_brief)
    pipeline.advance_asset(asset_id)

    session = factory()
    try:
        moments = moment_store.for_asset(session, asset_id)
        assert moments
        # Since detector 1.3 the index is the source's strong moments, and the
        # brief's 20-25s binds the montage cut from them (cutting.plan_cut),
        # not each moment - which stays under the originality gate's 6s.
        for row in moments:
            assert (row.end_s - row.start_s) <= 6.0
    finally:
        session.close()


# =============================================================================
# Nothing is paid for twice
# =============================================================================


@pytest.mark.usefixtures("wired")
def test_the_same_video_from_a_second_link_is_recognised_before_it_is_stored(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """Deduplication is the checksum's unique constraint; the second asset is
    failed against a named winner rather than quietly processed twice."""
    first = _register(cleanup)
    asset_tasks.ingest_asset(first)

    second = _register(cleanup)
    result = asset_tasks.ingest_asset(second)

    assert result["state"] == AssetState.FAILED.value
    assert str(first) in result["reason"]

    session = factory()
    try:
        loser = session.get(Asset, second)
        assert loser is not None
        assert loser.storage_key is None
    finally:
        session.close()


def test_a_second_transcription_of_the_same_asset_calls_no_provider(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    wired: tuple[InMemoryStorage, FakeMediaFetcher, FakeTranscriptionClient],
) -> None:
    """The one step in M3 that costs anything is the one with a cache."""
    _storage, _fetcher, transcriber = wired
    asset_id = _register(cleanup)
    asset_tasks.ingest_asset(asset_id)
    asset_tasks.transcribe_asset(asset_id)
    assert len(transcriber.calls) == 1

    # Put the asset back to STORED so the step can be re-driven, exactly as a
    # crash between the provider call and the transition would leave it.
    session = factory()
    try:
        asset = session.get(Asset, asset_id)
        assert asset is not None
        asset.state = AssetState.STORED.value
        session.commit()
    finally:
        session.close()

    result = asset_tasks.transcribe_asset(asset_id)

    assert result["cached"] is True
    assert len(transcriber.calls) == 1  # no second GPU minute


@pytest.mark.usefixtures("wired")
def test_transcription_is_booked_against_the_asset(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    asset_id = _register(cleanup)
    pipeline.advance_asset(asset_id)

    session = factory()
    try:
        costs = list(session.execute(select(Cost).where(Cost.asset_id == asset_id)).scalars().all())
        categories = {cost.category for cost in costs}
        assert CostCategory.TRANSCRIPTION.value in categories
        # Local transcription has no marginal provider cost. Recorded at zero
        # rather than omitted: "it cost nothing" and "nobody wrote it down" must
        # not look the same in the ledger.
        transcription = next(c for c in costs if c.category == CostCategory.TRANSCRIPTION.value)
        assert transcription.amount_actual == Decimal("0.000000")
        assert transcription.units["audio_seconds"]
    finally:
        session.close()


@pytest.mark.usefixtures("wired")
def test_detecting_twice_with_the_same_detector_is_refused(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """Moments are never overwritten: a published clip names one."""
    asset_id = _register(cleanup)
    pipeline.advance_asset(asset_id)

    session = factory()
    try:
        asset = session.get(Asset, asset_id)
        assert asset is not None
        asset.state = AssetState.TRANSCRIBED.value
        session.commit()
    finally:
        session.close()

    with pytest.raises(CrosError, match="already has moments"):
        asset_tasks.detect_moments(asset_id)


# =============================================================================
# Refusals
# =============================================================================


def test_a_download_that_fails_leaves_the_asset_failed_and_says_why(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID], wired: tuple[object, ...]
) -> None:
    asset_id = asset_tasks.register_asset(
        media_type="video/mp4", source_url="https://media.example.com/missing.mp4"
    )
    cleanup.append(asset_id)

    result = asset_tasks.ingest_asset(asset_id)

    assert result["state"] == AssetState.FAILED.value
    session = factory()
    try:
        asset = session.get(Asset, asset_id)
        assert asset is not None
        assert asset.state == AssetState.FAILED.value
        assert asset.state_reason and "Ingestion failed" in asset.state_reason
    finally:
        session.close()


def test_the_walk_stops_where_a_step_refused_and_carries_the_reason(
    cleanup: list[uuid.UUID],
    wired: tuple[InMemoryStorage, FakeMediaFetcher, FakeTranscriptionClient],
) -> None:
    """A pipeline with no transcriber wired walks as far as STORED, then says
    so. The refusal arrives at the step that needs the provider, not at
    start-up, which is what lets an asset be ingested without one."""
    storage, fetcher, _transcriber = wired
    asset_tasks.reset_content()
    asset_tasks.configure_content(storage=storage, fetcher=fetcher)
    asset_id = _register(cleanup)

    walk = pipeline.advance_asset(asset_id)

    assert walk.finished_in == AssetState.STORED.value
    assert walk.error is not None
    assert "transcription client" in walk.error


def test_a_transcriber_that_is_unavailable_does_not_fail_the_asset(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    wired: tuple[InMemoryStorage, FakeMediaFetcher, FakeTranscriptionClient],
) -> None:
    """faster-whisper missing, weights that will not load, a GPU refusing the
    compute type: none of them is a statement about the media. The asset stays
    in STORED and the walk carries the reason, so re-driving the same asset once
    the model is installed is all that is needed - where FAILED would mean
    re-ingesting the file to retry."""
    storage, fetcher, _transcriber = wired
    asset_tasks.reset_content()
    asset_tasks.configure_content(
        storage=storage,
        fetcher=fetcher,
        transcriber=FakeTranscriptionClient(
            fail_with=ProviderUnavailableError("faster-whisper is not installed")
        ),
    )
    asset_id = _register(cleanup)

    walk = pipeline.advance_asset(asset_id)

    assert walk.finished_in == AssetState.STORED.value
    assert walk.error is not None and "not installed" in walk.error
    session = factory()
    try:
        asset = session.get(Asset, asset_id)
        assert asset is not None
        assert asset.state == AssetState.STORED.value
    finally:
        session.close()


def test_a_transcriber_that_fails_on_the_media_does_fail_the_asset(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    wired: tuple[InMemoryStorage, FakeMediaFetcher, FakeTranscriptionClient],
) -> None:
    """The other side of the same rule. A decoder that cannot read this file has
    said something about this file, and the asset carries it."""
    storage, fetcher, _transcriber = wired
    asset_tasks.reset_content()
    asset_tasks.configure_content(
        storage=storage,
        fetcher=fetcher,
        transcriber=FakeTranscriptionClient(
            fail_with=ProviderError("Invalid data found when processing input")
        ),
    )
    asset_id = _register(cleanup)

    walk = pipeline.advance_asset(asset_id)

    assert walk.finished_in == AssetState.FAILED.value
    session = factory()
    try:
        asset = session.get(Asset, asset_id)
        assert asset is not None
        assert asset.state_reason and "Transcription failed" in asset.state_reason
    finally:
        session.close()


@pytest.mark.usefixtures("wired")
def test_the_kill_switch_stops_the_content_pipeline_mid_walk(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """An operator who stops the system expects content to stop advancing, not
    merely to stop being paid for."""
    asset_id = _register(cleanup)
    asset_tasks.ingest_asset(asset_id)

    switch = PostgresKillSwitch(session_factory=factory)
    switch.activate(reason="integration test", actor="tests")
    try:
        walk = pipeline.advance_asset(asset_id)
    finally:
        switch.deactivate(reason="integration test over", actor="tests")

    assert walk.finished_in == AssetState.STORED.value
    assert walk.error is not None


@pytest.mark.usefixtures("wired")
def test_an_asset_whose_speech_never_fills_the_window_is_indexed_empty(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """Finding nothing is an answer with reasons, not a failed asset."""
    asset_tasks.configure_content(
        transcriber=FakeTranscriptionClient(
            segments=(TranscriptSegment(0.0, 1.5, "Too short.", 0.9),)
        )
    )
    asset_id = _register(cleanup)

    walk = pipeline.advance_asset(asset_id)

    assert walk.finished_in == AssetState.INDEXED.value
    assert walk.error is None

    session = factory()
    try:
        assert moment_store.for_asset(session, asset_id) == []
    finally:
        session.close()

    detection = next(
        event
        for event in _events(factory, asset_id)
        if event.event_type == EventType.MOMENT_DETECTED.value
    )
    codes = {factor["code"] for factor in detection.payload["output"]["factors"]}
    assert "media_shorter_than_window" in codes


@pytest.mark.usefixtures("wired")
def test_an_empty_index_is_detected_again_in_place(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """INDEXED has no way back, so an index left empty by a detector bug is
    re-detected in place - never one that holds moments a clip may name."""
    asset_tasks.configure_content(
        transcriber=FakeTranscriptionClient(
            segments=(TranscriptSegment(0.0, 1.5, "Too short.", 0.9),)
        )
    )
    asset_id = _register(cleanup)
    assert pipeline.advance_asset(asset_id).finished_in == AssetState.INDEXED.value

    result = asset_tasks.redetect_empty(asset_id)

    assert result["moments"] == 0
    session = factory()
    try:
        assert asset_store.get(session, asset_id).state == AssetState.INDEXED.value
    finally:
        session.close()


@pytest.mark.usefixtures("wired")
def test_redetect_refuses_an_asset_that_is_not_indexed(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    asset_id = _register(cleanup)

    with pytest.raises(CrosError):
        asset_tasks.redetect_empty(asset_id)


# =============================================================================
# Storage
# =============================================================================


def test_the_stored_object_is_the_bytes_that_were_fetched(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    wired: tuple[InMemoryStorage, FakeMediaFetcher, FakeTranscriptionClient],
) -> None:
    storage, _fetcher, _transcriber = wired
    asset_id = _register(cleanup)
    asset_tasks.ingest_asset(asset_id)

    session = factory()
    try:
        asset = session.get(Asset, asset_id)
        assert asset is not None
        assert asset.storage_key is not None
        assert storage.raw(asset.storage_key) == PAYLOAD
    finally:
        session.close()


@pytest.mark.usefixtures("wired")
def test_the_transcript_round_trips_through_the_store(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """The detector reads transcripts through the port type, never through JSONB."""
    from cros.infrastructure.postgres.transcripts import transcript_store

    asset_id = _register(cleanup)
    pipeline.advance_asset(asset_id)

    session = factory()
    try:
        row = session.execute(
            select(Transcript).where(Transcript.asset_id == asset_id)
        ).scalar_one()
        transcript = transcript_store.transcript_of(row)
        assert len(transcript.segments) == len(SPEECH)
        assert transcript.segments[0].text == SPEECH[0]
        assert transcript.segments[0].confidence == pytest.approx(0.92)
        assert transcript.text.startswith(SPEECH[0])
    finally:
        session.close()


@pytest.mark.usefixtures("wired")
def test_a_moment_points_at_the_transcript_it_was_derived_from(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    asset_id = _register(cleanup)
    pipeline.advance_asset(asset_id)

    session = factory()
    try:
        transcript_id = session.execute(
            select(Transcript.id).where(Transcript.asset_id == asset_id)
        ).scalar_one()
        moments = list(
            session.execute(select(Moment).where(Moment.asset_id == asset_id)).scalars().all()
        )
        assert moments
        assert all(row.transcript_id == transcript_id for row in moments)
    finally:
        session.close()


@pytest.mark.usefixtures("wired")
def test_a_fetch_that_returns_the_wrong_media_type_never_reaches_storage(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
) -> None:
    asset_tasks.configure_content(
        fetcher=FakeMediaFetcher().register(URL, b"<html>nope</html>", content_type="text/html")
    )
    asset_id = _register(cleanup)

    result = asset_tasks.ingest_asset(asset_id)

    assert result["state"] == AssetState.FAILED.value
    session = factory()
    try:
        asset = session.get(Asset, asset_id)
        assert asset is not None
        assert asset.storage_key is None
    finally:
        session.close()


def test_the_fake_fetcher_refuses_an_unregistered_url() -> None:
    """A fetcher that invented a plausible video for an unknown URL would let
    ingestion appear to work against a source that does not exist."""
    with pytest.raises(ProviderError):
        FakeMediaFetcher().fetch(FetchRequest(url="https://nowhere.example.com/a.mp4"))


# =============================================================================
# A failed asset is the end of the attempt, not of the media
# =============================================================================


@pytest.mark.usefixtures("wired")
def test_a_transcription_that_failed_can_be_retried_on_the_stored_bytes(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """The case this was built for: twenty-four megabytes downloaded, stored,
    and then a transcriber that raised. Before this the only way back was to
    fetch the same video again - and for footage from a Drive folder somebody
    has since emptied, there was no way back at all."""
    asset_id = _register(cleanup)
    asset_tasks.configure_content(
        transcriber=FakeTranscriptionClient(fail_with=ProviderError("boom"))
    )
    pipeline.advance_asset(asset_id)

    session = factory()
    try:
        asset = session.get(Asset, asset_id)
        assert asset is not None and asset.state == AssetState.FAILED.value
        assert asset.storage_key
    finally:
        session.close()

    asset_tasks.configure_content(transcriber=FakeTranscriptionClient(segments=_segments()))
    outcome = asset_tasks.retry_asset(asset_id, by="tester")

    assert outcome["state"] == AssetState.STORED.value
    assert "Transcription failed" in outcome["was"]

    walk = pipeline.advance_asset(asset_id)

    assert walk.finished_in == AssetState.INDEXED.value


@pytest.mark.usefixtures("wired")
def test_a_retry_of_an_asset_with_no_stored_media_is_refused(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """The four assets that prompted this had failed at *ingestion*: no bytes
    were ever stored. Resetting one would produce a STORED asset with nothing
    under it, which fails again a download later with a worse message."""
    asset_id = asset_tasks.register_asset(
        media_type="video/mp4", source_url="https://media.example.com/missing.mp4"
    )
    cleanup.append(asset_id)
    asset_tasks.ingest_asset(asset_id)

    with pytest.raises(CrosError, match="nothing to retry"):
        asset_tasks.retry_asset(asset_id, by="tester")

    session = factory()
    try:
        asset = session.get(Asset, asset_id)
        assert asset is not None and asset.state == AssetState.FAILED.value
    finally:
        session.close()


@pytest.mark.usefixtures("wired")
def test_a_retry_of_an_asset_that_did_not_fail_is_refused(cleanup: list[uuid.UUID]) -> None:
    asset_id = _register(cleanup)
    pipeline.advance_asset(asset_id)

    with pytest.raises(CrosError):
        asset_tasks.retry_asset(asset_id, by="tester")


@pytest.mark.usefixtures("wired")
def test_a_discarded_asset_leaves_the_fault_and_keeps_the_record(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """PURGED already means the bytes are gone, which for these rows is simply
    true. What must survive is why: the transition carries both the operator's
    reason and the failure it closes, and the events table is append-only."""
    asset_id = asset_tasks.register_asset(
        media_type="video/mp4", source_url="https://media.example.com/missing.mp4"
    )
    cleanup.append(asset_id)
    asset_tasks.ingest_asset(asset_id)

    outcome = asset_tasks.discard_asset(asset_id, reason="the Drive folder is empty", by="tester")

    assert outcome["state"] == AssetState.PURGED.value
    session = factory()
    try:
        asset = session.get(Asset, asset_id)
        assert asset is not None and asset.state == AssetState.PURGED.value
        assert asset.state_reason is not None
        assert "the Drive folder is empty" in asset.state_reason
        assert "Ingestion failed" in asset.state_reason
    finally:
        session.close()

    reasons = [event.reason for event in _events(factory, asset_id)]
    assert any(reason and "Ingestion failed" in reason for reason in reasons)


@pytest.mark.usefixtures("wired")
def test_nothing_automatic_moves_an_asset_out_of_failed(
    factory: sessionmaker[Session], cleanup: list[uuid.UUID]
) -> None:
    """The reason FAILED could stop being terminal. The walk has no step keyed
    on it, so an asset only ever leaves by somebody typing its id."""
    asset_id = asset_tasks.register_asset(
        media_type="video/mp4", source_url="https://media.example.com/missing.mp4"
    )
    cleanup.append(asset_id)
    asset_tasks.ingest_asset(asset_id)

    walk = pipeline.advance_asset(asset_id)

    assert walk.visited == (AssetState.FAILED.value,)
    assert walk.finished_in == AssetState.FAILED.value
