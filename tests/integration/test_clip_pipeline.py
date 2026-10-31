"""The clip pipeline end to end (SPEC 24, SPEC 25).

Unit tests already prove the planner refuses what it should and QC catches what
it can. What only a real database shows is that the steps *compose*: that a clip
walks its states in order, that the plan it was rendered from is on the row
rather than only in a log, that QC reads that stored plan back rather than
re-deriving one, and that a refusal leaves something an operator can act on.

The renderer is the fake throughout. What it fakes is the encoder; everything
around it - the plan, the transitions, the stored provenance, the QC comparison -
is the real thing, and the real FFmpeg adapter is exercised against its own
suite and against a real file by hand.
"""

from __future__ import annotations

import io
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from cros.cli import clips as clips_cli
from cros.core.domain.enums import ClipState, ContentType, CostCategory
from cros.core.domain.events import Actor, EventType
from cros.core.domain.rules_spec import ContentConstraints, RulesSpec
from cros.core.domain.state_machine import get_machine
from cros.core.errors import CrosError, KillSwitchActiveError
from cros.core.policies import load_economic_policy, load_render_policy
from cros.core.ports.brief_parser import ParseResult
from cros.core.ports.usage import Money, Usage
from cros.core.render import MediaProbe, TemplateSpec
from cros.infrastructure.fakes import FakeVideoRenderer, InMemoryStorage
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.costs import cost_store
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.models import (
    Asset,
    Campaign,
    Clip,
    Cost,
    Event,
    Moment,
    Template,
    Transcript,
)
from cros.infrastructure.postgres.templates import template_store
from cros.infrastructure.workers import clip_tasks, guards, pipeline

pytestmark = pytest.mark.integration

SOURCE_KEY = "assets/test/source.mp4"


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
) -> Iterator[tuple[InMemoryStorage, FakeVideoRenderer]]:
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)
    guards.set_kill_switch(PostgresKillSwitch(session_factory=factory))

    storage = InMemoryStorage()
    renderer = FakeVideoRenderer(storage=storage)
    clip_tasks.configure_clips(renderer=renderer)

    yield storage, renderer

    guards.set_kill_switch(None)
    clip_tasks.reset_clips()


@pytest.fixture
def cleanup(factory: sessionmaker[Session]) -> Iterator[list[uuid.UUID]]:
    """Remove what a test created, costs first.

    ``costs.clip_id`` is ``ON DELETE SET NULL`` and ``ck_costs_has_attribution``
    wants at least one attribution, so a clip that spent anything cannot be
    deleted until its costs are.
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
def template(factory: sessionmaker[Session]) -> Iterator[uuid.UUID]:
    session = factory()
    try:
        row = template_store.create(
            session,
            name=f"vertical-{uuid.uuid4().hex[:8]}",
            spec=TemplateSpec(
                content_type=ContentType.CREATIVE_CLIP,
                width=1080,
                height=1920,
                captions={"enabled": True},
            ),
        )
        session.commit()
        template_id = row.id
        name = row.name
    finally:
        session.close()

    yield template_id

    session = factory()
    try:
        session.execute(delete(Template).where(Template.name == name))
        session.commit()
    finally:
        session.close()


def _asset_with_moment(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    storage: InMemoryStorage,
    *,
    renderer: FakeVideoRenderer | None = None,
    campaign_id: uuid.UUID | None = None,
    duration_s: float = 120.0,
    span: tuple[float, float] = (10.0, 40.0),
) -> tuple[uuid.UUID, uuid.UUID]:
    """A stored, transcribed, indexed asset - what M3 leaves behind."""
    storage.put(SOURCE_KEY, io.BytesIO(b"source bytes" * 1000), content_type="video/mp4")
    if renderer is not None:
        # What the source measures as. Declared rather than inferred from the
        # fixture's byte count, which is twelve kilobytes of nothing.
        renderer.register_probe(
            SOURCE_KEY,
            MediaProbe(
                duration_s=Decimal(str(duration_s)),
                width=1920,
                height=1080,
                size_bytes=12_000,
                has_audio=True,
                video_codec="h264",
                audio_codec="aac",
            ),
        )
    session = factory()
    try:
        asset = Asset(
            campaign_id=campaign_id,
            media_type="video/mp4",
            state="INDEXED",
            state_reason="Indexed by the test fixture.",
            storage_key=SOURCE_KEY,
            checksum_sha256=uuid.uuid4().hex + uuid.uuid4().hex,
            size_bytes=12_000,
            duration_s=duration_s,
            extra={"note": "clip pipeline fixture"},
        )
        session.add(asset)
        session.flush()
        transcript = Transcript(
            asset_id=asset.id,
            model_id="fake-whisper-medium",
            language="en",
            segments=[
                {"start_s": 10.0, "end_s": 14.0, "text": "Most people think focus is willpower."},
                {"start_s": 14.0, "end_s": 20.0, "text": "It is not about willpower at all."},
                {"start_s": 20.0, "end_s": 26.0, "text": "It is about removing interruptions."},
            ],
            full_text=(
                "Most people think focus is willpower. It is not about willpower at all. "
                "It is about removing interruptions."
            ),
        )
        session.add(transcript)
        session.flush()
        moment = Moment(
            asset_id=asset.id,
            transcript_id=transcript.id,
            start_s=span[0],
            end_s=span[1],
            score=0.81,
            reason="a detected moment",
            transcript_excerpt="Most people think focus is willpower.",
            detector_version="transcript-1.0",
        )
        session.add(moment)
        session.commit()
        cleanup.append(asset.id)
        return asset.id, moment.id
    finally:
        session.close()


def _campaign(factory: sessionmaker[Session], constraints: ContentConstraints) -> uuid.UUID:
    session = factory()
    try:
        campaign = Campaign(
            source="test-source",
            external_id=f"ext-{uuid.uuid4().hex[:12]}",
            title="Clip campaign",
            raw_brief="Vertical clips only.",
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
                rules=RulesSpec(advertiser="Acme", content=constraints),
                parser_version="test-parser-1",
                model_id="test-model",
                content_hash=campaign.content_hash,
            ),
        )
        session.commit()
        return campaign.id
    finally:
        session.close()


def _clip(factory: sessionmaker[Session], clip_id: uuid.UUID) -> Clip:
    session = factory()
    try:
        clip = session.get(Clip, clip_id)
        assert clip is not None
        return clip
    finally:
        session.close()


def _template_name(factory: sessionmaker[Session], template_id: uuid.UUID) -> str:
    session = factory()
    try:
        return template_store.get(session, template_id).name
    finally:
        session.close()


# =============================================================================
# The whole walk
# =============================================================================


def test_a_moment_becomes_a_reviewable_clip(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """The property M4 is for: a span someone indexed becomes a file with a
    plan, a checksum and a QC report, waiting for a person to watch it."""
    storage, _renderer = wired
    _asset_id, moment_id = _asset_with_moment(factory, cleanup, storage, renderer=_renderer)

    clip_id = clip_tasks.create_clip(moment_id, template_name=_template_name(factory, template))
    walk = pipeline.advance_clip(clip_id)

    assert walk.visited == (
        ClipState.MOMENT_DETECTED.value,
        ClipState.CLIP_GENERATED.value,
        ClipState.VIDEO_REVIEW_REQUIRED.value,
    )
    clip = _clip(factory, clip_id)
    assert clip.storage_key and storage.exists(clip.storage_key)
    assert clip.checksum_sha256
    assert clip.duration_s == pytest.approx(30.0)
    assert (clip.width, clip.height) == (1080, 1920)
    assert clip.qc_report is not None and clip.qc_report["passed"] is True


def test_the_plan_that_ran_is_on_the_row(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """Not only in the audit event. The adjustments and disclosures behind a
    clip are conclusions the system needs to query - which is the lesson
    ``cleared_types`` taught by sitting in an event payload from M1 until it
    was moved onto the spec it was computed against."""
    storage, _renderer = wired
    _asset_id, moment_id = _asset_with_moment(factory, cleanup, storage, renderer=_renderer)

    clip_id = clip_tasks.create_clip(moment_id, template_name=_template_name(factory, template))
    pipeline.advance_clip(clip_id)

    clip = _clip(factory, clip_id)
    assert clip.render_plan is not None
    plan = clip.render_plan["plan"]
    assert plan["start_s"] == "10.000"
    assert [op["kind"] for op in plan["ops"]] == [
        "trim",
        "reframe",
        "burn_captions",
        "normalise_audio",
    ]
    assert clip.renderer_version == load_render_policy().renderer_version


def test_every_step_leaves_an_event_that_explains_itself(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    storage, _renderer = wired
    _asset_id, moment_id = _asset_with_moment(factory, cleanup, storage, renderer=_renderer)
    clip_id = clip_tasks.create_clip(moment_id, template_name=_template_name(factory, template))

    pipeline.advance_clip(clip_id)

    session = factory()
    try:
        events = list(
            session.execute(
                select(Event).where(Event.entity_id == clip_id).order_by(Event.occurred_at)
            )
            .scalars()
            .all()
        )
    finally:
        session.close()

    types = [event.event_type for event in events]
    assert EventType.CLIP_GENERATED.value in types
    assert EventType.QC_PASSED.value in types
    assert all(event.reason for event in events), "every event says why"


def test_the_render_is_booked_against_the_clip(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """At zero, which is honest for local CPU - and the seconds are what a
    hosted renderer would bill for."""
    storage, _renderer = wired
    _asset_id, moment_id = _asset_with_moment(factory, cleanup, storage, renderer=_renderer)
    clip_id = clip_tasks.create_clip(moment_id, template_name=_template_name(factory, template))

    pipeline.advance_clip(clip_id)

    session = factory()
    try:
        costs = list(session.execute(select(Cost).where(Cost.clip_id == clip_id)).scalars().all())
    finally:
        session.close()
    assert len(costs) == 1
    assert costs[0].category == CostCategory.COMPUTE.value
    assert costs[0].units["clip_seconds"] == "30.000"


# =============================================================================
# Caching and idempotency
# =============================================================================


def test_asking_for_the_same_clip_twice_returns_the_first_one(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """The same moment, the same template and the same renderer are the same
    clip. Encoding it twice would cost minutes and produce identical bytes."""
    storage, _renderer = wired
    _asset_id, moment_id = _asset_with_moment(factory, cleanup, storage, renderer=_renderer)
    name = _template_name(factory, template)

    first = clip_tasks.create_clip(moment_id, template_name=name)
    second = clip_tasks.create_clip(moment_id, template_name=name)

    assert first == second


def test_a_variant_of_a_rejected_clip_is_a_new_clip(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """SPEC 25: nothing rejected is ever revived. "Make another one" points at
    the old row and starts a new one, so the rejection stays on the record."""
    storage, _renderer = wired
    _asset_id, moment_id = _asset_with_moment(factory, cleanup, storage, renderer=_renderer)
    name = _template_name(factory, template)
    original = clip_tasks.create_clip(moment_id, template_name=name)

    variant = clip_tasks.create_clip(moment_id, template_name=name, parent_clip_id=original)

    assert variant != original
    assert _clip(factory, variant).parent_clip_id == original


# =============================================================================
# Refusals
# =============================================================================


def test_a_refused_plan_leaves_the_clip_where_it_is_and_says_why(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """ "The brief does not accept 9:16" is fixed by choosing another template
    and re-driving this clip - not by throwing it away. So the clip keeps its
    state, and the reasons land on the row."""
    storage, _renderer = wired
    campaign_id = _campaign(factory, ContentConstraints(allowed_aspect_ratios=("16:9",)))
    _asset_id, moment_id = _asset_with_moment(
        factory, cleanup, storage, renderer=_renderer, campaign_id=campaign_id
    )
    clip_id = clip_tasks.create_clip(moment_id, template_name=_template_name(factory, template))

    walk = pipeline.advance_clip(clip_id)

    assert walk.finished_in == ClipState.MOMENT_DETECTED.value
    assert walk.error is not None and "9:16" in walk.error
    clip = _clip(factory, clip_id)
    assert clip.render_plan is not None
    assert clip.render_plan["plan"] is None
    assert any(
        factor["code"] == "aspect_ratio_not_allowed" for factor in clip.render_plan["factors"]
    )

    session = factory()
    try:
        session.execute(delete(Campaign).where(Campaign.id == campaign_id))
        session.commit()
    finally:
        session.close()


def test_a_day_with_no_budget_left_encodes_nothing(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """The ceiling asked before the encode, not discovered after it.

    Scoring has refused to recommend over-budget work since M2; the render path
    checked nothing, so a clip driven by hand spent whatever it spent and the
    first record was a ``costs`` row written afterwards.
    """
    storage, renderer = wired
    asset_id, moment_id = _asset_with_moment(factory, cleanup, storage, renderer=renderer)

    # Today's whole infrastructure budget, and then some, already gone.
    session = factory()
    try:
        cost_store.record(
            session,
            Usage(
                provider="test",
                category=CostCategory.COMPUTE,
                cost=Money(Decimal("6.00")),
            ),
            asset_id=asset_id,
            fallback_identity={"asset": asset_id, "purpose": "budget-test"},
        )
        session.commit()
    finally:
        session.close()

    clip_id = clip_tasks.create_clip(moment_id, template_name=_template_name(factory, template))

    walk = pipeline.advance_clip(clip_id)

    assert walk.finished_in == ClipState.MOMENT_DETECTED.value
    assert walk.error is not None and "infrastructure budget" in walk.error
    # The point of the guard: the renderer was never asked to do anything.
    assert renderer.requests == []

    clip = _clip(factory, clip_id)
    # The plan is on the row even though nothing ran. It is what *would* have
    # been encoded, and comparing it against the ceiling is the operator's job.
    assert clip.render_plan is not None
    assert clip.render_plan["plan"] is not None
    assert "budget" in (clip.state_reason or "")


def test_a_clip_over_the_per_clip_ceiling_encodes_nothing(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other ceiling, and the one waiting does not fix.

    The shipped recipes cost about a penny against a 0.50 ceiling, so this can
    only be provoked by moving the ceiling - which is the honest way to test a
    backstop that today's numbers cannot reach.
    """
    storage, renderer = wired
    real = load_economic_policy()
    monkeypatch.setattr(
        clip_tasks,
        "load_economic_policy",
        lambda: real.model_copy(
            update={
                "budgets": real.budgets.model_copy(update={"max_cost_per_clip": Decimal("0.0001")})
            }
        ),
    )
    _asset_id, moment_id = _asset_with_moment(factory, cleanup, storage, renderer=renderer)
    clip_id = clip_tasks.create_clip(moment_id, template_name=_template_name(factory, template))

    walk = pipeline.advance_clip(clip_id)

    assert walk.finished_in == ClipState.MOMENT_DETECTED.value
    assert walk.error is not None and "per-clip ceiling" in walk.error
    assert renderer.requests == []
    # Not "come back tomorrow": this refusal is the same tomorrow.
    assert "operator's call" in (_clip(factory, clip_id).state_reason or "")


def test_a_clip_whose_file_does_not_match_its_plan_fails_qc(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    db_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """And ``QC_FAILED`` is terminal: the row stays as the record that this
    attempt happened, and another clip is a new row."""
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(
        session_module,
        "_session_factory",
        sessionmaker(bind=db_engine, expire_on_commit=False, future=True),
    )
    guards.set_kill_switch(PostgresKillSwitch(session_factory=factory))
    storage = InMemoryStorage()
    # An encoder that produced ten seconds where thirty were planned: the clip
    # is the right shape, the right codec and the wrong span.
    renderer = FakeVideoRenderer(storage=storage, duration_drift=Decimal("-20"))
    clip_tasks.configure_clips(renderer=renderer)
    try:
        _asset_id, moment_id = _asset_with_moment(factory, cleanup, storage, renderer=renderer)
        clip_id = clip_tasks.create_clip(moment_id, template_name=_template_name(factory, template))

        walk = pipeline.advance_clip(clip_id)

        assert walk.finished_in == ClipState.QC_FAILED.value
        clip = _clip(factory, clip_id)
        assert clip.qc_report is not None
        assert clip.qc_report["failed"] == ["duration_within_tolerance"]
    finally:
        guards.set_kill_switch(None)
        clip_tasks.reset_clips()


def test_qc_checks_the_stored_plan_rather_than_a_fresh_one(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """A policy edited between the render and the check must not change what
    the clip is checked against - otherwise QC compares the file with a plan
    nothing ever executed."""
    storage, _renderer = wired
    _asset_id, moment_id = _asset_with_moment(factory, cleanup, storage, renderer=_renderer)
    clip_id = clip_tasks.create_clip(moment_id, template_name=_template_name(factory, template))
    clip_tasks.generate_clip(clip_id)

    # The stored plan is edited to something the file does not satisfy. If QC
    # re-planned, it would not notice.
    session = factory()
    try:
        clip = session.get(Clip, clip_id)
        assert clip is not None
        document = dict(clip.render_plan or {})
        plan = dict(document["plan"])
        plan["width"] = 720
        document["plan"] = plan
        clip.render_plan = document
        session.commit()
    finally:
        session.close()

    result = clip_tasks.qc_clip(clip_id)

    assert result["passed"] is False
    assert result["failed"] == ["frame_matches_plan"]


def test_the_kill_switch_stops_the_clip_pipeline(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    storage, _renderer = wired
    _asset_id, moment_id = _asset_with_moment(factory, cleanup, storage, renderer=_renderer)
    clip_id = clip_tasks.create_clip(moment_id, template_name=_template_name(factory, template))

    switch = PostgresKillSwitch(session_factory=factory)
    switch.activate(reason="integration test", actor="tests")
    try:
        walk = pipeline.advance_clip(clip_id)
    finally:
        switch.deactivate(reason="integration test over", actor="tests")

    assert walk.finished_in == ClipState.MOMENT_DETECTED.value
    assert walk.error is not None


def test_a_pipeline_with_no_renderer_refuses_at_the_step_that_needs_one(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    storage, _renderer = wired
    _asset_id, moment_id = _asset_with_moment(factory, cleanup, storage, renderer=_renderer)
    clip_id = clip_tasks.create_clip(moment_id, template_name=_template_name(factory, template))
    clip_tasks.reset_clips()

    with pytest.raises(CrosError, match="renderer"):
        clip_tasks.generate_clip(clip_id)


# =============================================================================
# The human's decision
#
# The two transitions out of VIDEO_REVIEW_REQUIRED. Until they existed, M4
# rendered clips that passed QC, parked at the human's door and could never be
# let through by any route - the control vocabulary is campaign-only and the
# CLI had no verb for it. These are what close that.
# =============================================================================


def _reviewable(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
    *,
    original: bool = True,
) -> uuid.UUID:
    """One clip walked as far as a machine can take it."""
    storage, renderer = wired
    _asset_id, moment_id = _asset_with_moment(factory, cleanup, storage, renderer=renderer)
    clip_id = clip_tasks.create_clip(moment_id, template_name=_template_name(factory, template))
    walk = pipeline.advance_clip(clip_id)
    assert walk.finished_in == ClipState.VIDEO_REVIEW_REQUIRED.value
    if original:
        _set_originality(factory, clip_id, {"passed": True, "failures": []})
    return clip_id


def _set_originality(
    factory: sessionmaker[Session], clip_id: uuid.UUID, verdict: dict[str, Any] | None
) -> None:
    """Overwrite the originality verdict QC wrote.

    The walked clip is one moment, one cut - which is exactly what the gate
    refuses - so a test about approval's mechanics states the verdict instead.
    """
    session = factory()
    try:
        clip = session.get(Clip, clip_id)
        assert clip is not None
        report = dict(clip.qc_report or {})
        if verdict is None:
            report.pop("originality", None)
        else:
            report["originality"] = verdict
        clip.qc_report = report
        session.commit()
    finally:
        session.close()


def test_a_single_trim_of_the_source_cannot_be_approved(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """The shape TikTok struck as unoriginal content on 2026-10-31."""
    clip_id = _reviewable(factory, cleanup, template, wired, original=False)

    verdict = (_clip(factory, clip_id).qc_report or {})["originality"]
    assert verdict["passed"] is False
    with pytest.raises(CrosError, match="unoriginal content"):
        clip_tasks.approve_clip(clip_id, actor=Actor.human("tester"))
    assert _clip(factory, clip_id).state == ClipState.VIDEO_REVIEW_REQUIRED.value


def test_a_clip_never_checked_for_originality_cannot_be_approved(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    clip_id = _reviewable(factory, cleanup, template, wired)
    _set_originality(factory, clip_id, None)

    with pytest.raises(CrosError, match="never checked for originality"):
        clip_tasks.approve_clip(clip_id, actor=Actor.human("tester"))


def test_a_watched_clip_can_be_approved(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """The property that closes M4: a rendered clip is actually acceptable."""
    clip_id = _reviewable(factory, cleanup, template, wired)

    result = clip_tasks.approve_clip_guarded(clip_id, actor=Actor.human("tester"))

    assert result["state"] == ClipState.HUMAN_APPROVED.value
    assert _clip(factory, clip_id).state == ClipState.HUMAN_APPROVED.value


def test_approval_stops_at_human_approved(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """Approving is not publishing. M6 does not exist, and nothing pretends it does.

    The walk must find nothing to do at HUMAN_APPROVED: a step there would
    carry an approved clip into a publisher that was never built.
    """
    clip_id = _reviewable(factory, cleanup, template, wired)
    clip_tasks.approve_clip_guarded(clip_id, actor=Actor.human("tester"))

    walk = pipeline.advance_clip(clip_id)

    assert walk.visited == (ClipState.HUMAN_APPROVED.value,)
    assert walk.finished_in == ClipState.HUMAN_APPROVED.value
    assert _clip(factory, clip_id).state == ClipState.HUMAN_APPROVED.value


def test_a_watched_clip_can_be_rejected_and_stays_rejected(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """SPEC 25: HUMAN_REJECTED has no way out, so nothing can revive it."""
    clip_id = _reviewable(factory, cleanup, template, wired)

    clip_tasks.reject_clip(clip_id, reason="the crop cuts his head off", actor=Actor.human("t"))

    assert _clip(factory, clip_id).state == ClipState.HUMAN_REJECTED.value
    # Not merely "the pipeline declines to move it" - the machine forbids it.
    assert get_machine("clip").is_terminal(ClipState.HUMAN_REJECTED.value)
    with pytest.raises(CrosError):
        clip_tasks.approve_clip_guarded(clip_id, actor=Actor.human("t"))


def test_a_rejection_without_a_reason_is_refused(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """It is terminal and nothing else records what was wrong with the clip.

    Checked in the task, not only in the CLI, because the CLI will not be the
    only caller once a clip card exists.
    """
    clip_id = _reviewable(factory, cleanup, template, wired)

    with pytest.raises(CrosError, match="needs a reason"):
        clip_tasks.reject_clip(clip_id, reason="   ", actor=Actor.human("tester"))

    assert _clip(factory, clip_id).state == ClipState.VIDEO_REVIEW_REQUIRED.value


def test_a_decision_on_a_clip_that_moved_on_is_refused(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """A second approval finds the clip elsewhere and refuses it.

    The same staleness guarantee a Telegram button gets from ``expected_from``,
    reached here through a plain second invocation - two terminals open on the
    same clip is the ordinary way this happens.
    """
    clip_id = _reviewable(factory, cleanup, template, wired)
    clip_tasks.approve_clip_guarded(clip_id, actor=Actor.human("tester"))

    with pytest.raises(CrosError, match="not in the expected state"):
        clip_tasks.approve_clip_guarded(clip_id, actor=Actor.human("tester"))


def test_an_unwatched_clip_cannot_be_approved(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """Nothing may skip the review by approving a clip that never reached it."""
    storage, renderer = wired
    _asset_id, moment_id = _asset_with_moment(factory, cleanup, storage, renderer=renderer)
    clip_id = clip_tasks.create_clip(moment_id, template_name=_template_name(factory, template))

    with pytest.raises(CrosError, match="not in the expected state"):
        clip_tasks.approve_clip_guarded(clip_id, actor=Actor.human("tester"))

    assert _clip(factory, clip_id).state == ClipState.MOMENT_DETECTED.value


def test_the_kill_switch_stops_approval_but_not_rejection(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """The switch stops advancement, not withdrawal.

    The same asymmetry ``ControlPlane._ensure_allowed`` applies to campaigns.
    An approval moves a clip toward publication and is exactly what an operator
    who threw the switch meant to halt; a rejection only reduces what the
    system will do, and the person who has just halted everything is the one
    who should still be able to clear the queue.
    """
    approved = _reviewable(factory, cleanup, template, wired)
    rejected = _reviewable(factory, cleanup, template, wired)

    switch = PostgresKillSwitch(session_factory=factory)
    switch.activate(reason="integration test", actor="tests")
    try:
        with pytest.raises(KillSwitchActiveError):
            clip_tasks.approve_clip_guarded(approved, actor=Actor.human("tester"))

        clip_tasks.reject_clip(rejected, reason="not usable", actor=Actor.human("tester"))
    finally:
        switch.deactivate(reason="integration test over", actor="tests")

    assert _clip(factory, approved).state == ClipState.VIDEO_REVIEW_REQUIRED.value
    assert _clip(factory, rejected).state == ClipState.HUMAN_REJECTED.value


def test_a_decision_names_who_made_it(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
) -> None:
    """ "Why is this clip approved?" has to have an answer with a person in it.

    ``VIDEO_APPROVED`` and ``VIDEO_REJECTED`` were reserved in M0's vocabulary
    and unused until now; a decision recorded as a bare STATE_TRANSITIONED
    would be indistinguishable from something the pipeline did on its own.
    """
    clip_id = _reviewable(factory, cleanup, template, wired)
    clip_tasks.approve_clip_guarded(
        clip_id, reason="watched it, the captions land", actor=Actor.human("tester")
    )

    session = factory()
    try:
        event = session.execute(
            select(Event)
            .where(Event.entity_id == clip_id, Event.event_type == EventType.VIDEO_APPROVED.value)
            .order_by(Event.occurred_at.desc())
        ).scalar_one()
        assert "tester" in event.actor
        assert "HUMAN" in event.actor
        assert event.reason == "watched it, the captions land"
    finally:
        session.close()


# =============================================================================
# The operator's way in
#
# The CLI is a transport with no rules of its own, so these assert only what
# belongs to a transport: that the verbs reach the decision, and that the one
# piece of input validation a terminal owes its user happens before anything
# is written.
# =============================================================================


def test_the_cli_approves_a_clip(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
    capsys: pytest.CaptureFixture[str],
) -> None:
    clip_id = _reviewable(factory, cleanup, template, wired)

    assert clips_cli.main(["--approve", str(clip_id)]) == 0

    printed = capsys.readouterr().out
    assert ClipState.HUMAN_APPROVED.value in printed
    # Said out loud, because "approved" reads like "published" to a tired human,
    # and now that a publisher exists the message has to name the command that
    # does it rather than the milestone that did not.
    assert "Nothing picks it up on its own" in printed
    assert "cros.cli.publish --prepare" in printed
    assert _clip(factory, clip_id).state == ClipState.HUMAN_APPROVED.value


def test_the_cli_refuses_a_rejection_with_no_reason_before_touching_the_clip(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
    capsys: pytest.CaptureFixture[str],
) -> None:
    clip_id = _reviewable(factory, cleanup, template, wired)

    assert clips_cli.main(["--reject", str(clip_id)]) == 2

    assert "--reason" in capsys.readouterr().err
    assert _clip(factory, clip_id).state == ClipState.VIDEO_REVIEW_REQUIRED.value


def test_the_cli_rejects_a_clip_and_says_how_to_try_again(
    factory: sessionmaker[Session],
    cleanup: list[uuid.UUID],
    template: uuid.UUID,
    wired: tuple[InMemoryStorage, FakeVideoRenderer],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A terminal state is a dead end unless the way forward is named."""
    clip_id = _reviewable(factory, cleanup, template, wired)

    assert clips_cli.main(["--reject", str(clip_id), "--reason", "captions overlap"]) == 0

    printed = capsys.readouterr().out
    assert "Terminal" in printed
    assert f"--parent {clip_id}" in printed
    assert _clip(factory, clip_id).state == ClipState.HUMAN_REJECTED.value


# =============================================================================
# Templates
# =============================================================================


def test_a_template_is_versioned_rather_than_edited(
    factory: sessionmaker[Session],
) -> None:
    """Clips point at the version they were made from, so the old one has to
    stay: a published clip whose template could change is unreproducible."""
    name = f"versioned-{uuid.uuid4().hex[:8]}"
    session = factory()
    try:
        first = template_store.create(
            session,
            name=name,
            spec=TemplateSpec(content_type=ContentType.DIRECT_CLIP, width=1080, height=1920),
        )
        second = template_store.create(
            session,
            name=name,
            spec=TemplateSpec(content_type=ContentType.DIRECT_CLIP, width=1080, height=1080),
        )
        session.commit()

        assert (first.version, second.version) == (1, 2)
        assert template_store.by_name(session, name).version == 2
        assert (
            template_store.spec_of(template_store.by_name(session, name, version=1)).height == 1920
        )
    finally:
        session.execute(delete(Template).where(Template.name == name))
        session.commit()
        session.close()


def test_a_stored_template_that_no_longer_validates_is_refused(
    factory: sessionmaker[Session],
) -> None:
    """The column is JSONB and rows can be hand-edited. Validated on read, a
    template that lost a field is a configuration error rather than a render
    that quietly omits whatever the unreadable part described."""
    name = f"broken-{uuid.uuid4().hex[:8]}"
    session = factory()
    try:
        row = template_store.create(
            session,
            name=name,
            spec=TemplateSpec(content_type=ContentType.DIRECT_CLIP, width=1080, height=1920),
        )
        row.spec = {"content_type": "B_CREATIVE_CLIP", "width": 1080}  # no height
        session.commit()

        with pytest.raises(CrosError, match="no longer validates"):
            template_store.spec_of(row)
    finally:
        session.execute(delete(Template).where(Template.name == name))
        session.commit()
        session.close()
