"""A spoken source's strong moments, known at indexing and chosen from at cutting.

The operator's order, against a real database: the bot first knows the strong
moments of the *source* - ``detect_moments`` stores them as the asset's index,
judged by the model when one is wired - and only then does ``cut_asset`` choose
the best of them. The unit files prove each half; this proves they compose:
that what is stored is the strong moments, that the cut opens on the best one,
that the pieces carry the index's own reason to the Montage page, and that a
judge which fails leaves the detector's index standing rather than none.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from decimal import Decimal

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker

from _aix_transcript import AIX_LINES
from cros.core.domain.enums import ContentType
from cros.core.errors import ProviderUnavailableError
from cros.core.policies import load_render_policy
from cros.core.ports.llm import LLMRequest, LLMResponse
from cros.core.ports.usage import ProviderCall
from cros.core.render import TemplateSpec
from cros.infrastructure.fakes import FakeLLMClient
from cros.infrastructure.postgres import session as session_module
from cros.infrastructure.postgres.models import Asset, Clip, Cost, Moment, Template, Transcript
from cros.infrastructure.postgres.templates import template_store
from cros.infrastructure.workers import asset_tasks, clip_tasks

pytestmark = pytest.mark.integration

_TEMPLATE = f"beats-{uuid.uuid4().hex[:8]}"


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=db_engine, expire_on_commit=False, future=True)


@pytest.fixture
def wired(
    db_engine: Engine, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    monkeypatch.setattr(session_module, "_engine", db_engine)
    monkeypatch.setattr(session_module, "_session_factory", factory)
    yield
    asset_tasks.reset_content()


@pytest.fixture
def template(factory: sessionmaker[Session]) -> Iterator[str]:
    session = factory()
    try:
        template_store.create(
            session,
            name=_TEMPLATE,
            spec=TemplateSpec(content_type=ContentType.CREATIVE_CLIP, width=1080, height=1920),
        )
        session.commit()
    finally:
        session.close()
    yield _TEMPLATE
    session = factory()
    try:
        session.execute(delete(Template).where(Template.name == _TEMPLATE))
        session.commit()
    finally:
        session.close()


@pytest.fixture
def transcribed(factory: sessionmaker[Session]) -> Iterator[uuid.UUID]:
    """A transcribed spoken source, not yet indexed: nothing is known about it."""
    session = factory()
    try:
        asset = Asset(
            media_type="video/mp4",
            state="TRANSCRIBED",
            state_reason="Transcribed by the strong-moment fixture.",
            storage_key="assets/test/strong.mp4",
            checksum_sha256=uuid.uuid4().hex + uuid.uuid4().hex,
            size_bytes=12_000,
            duration_s=142.0,
            # The template this test made, so the planner has nothing to choose.
            extra={"clip_template": _TEMPLATE},
        )
        session.add(asset)
        session.flush()
        session.add(
            Transcript(
                asset_id=asset.id,
                model_id="fake-whisper-medium",
                language="en",
                segments=[
                    {"start_s": a, "end_s": b, "text": t, "confidence": 0.9}
                    for a, b, t in AIX_LINES
                ],
                full_text=" ".join(t for _, _, t in AIX_LINES),
            )
        )
        session.commit()
        asset_id = asset.id
    finally:
        session.close()
    yield asset_id
    session = factory()
    try:
        session.execute(delete(Cost).where(Cost.asset_id == asset_id))
        session.execute(delete(Clip).where(Clip.asset_id == asset_id))
        session.execute(delete(Asset).where(Asset.id == asset_id))
        session.commit()
    finally:
        session.close()


class _Judge(FakeLLMClient):
    """Rates every line it is offered, the first highest."""

    def complete(self, request: LLMRequest) -> ProviderCall[LLMResponse]:
        offered = request.messages[-1].content.count("\n")
        self.queue_json(
            {
                "ratings": [
                    {"line": n, "score": 9 if n == 1 else 4, "why": f"line {n}"}
                    for n in range(1, offered + 1)
                ]
            }
        )
        return super().complete(request)


def _index(factory: sessionmaker[Session], asset_id: uuid.UUID) -> list[Moment]:
    session = factory()
    try:
        return list(
            session.scalars(
                select(Moment)
                .where(Moment.asset_id == asset_id)
                .order_by(Moment.score.desc(), Moment.start_s)
            )
        )
    finally:
        session.close()


def _pieces(factory: sessionmaker[Session], clip_id: str) -> list[dict[str, str]]:
    session = factory()
    try:
        clip = session.get(Clip, uuid.UUID(clip_id))
        assert clip is not None
        return list(clip.assembled_from or [])
    finally:
        session.close()


def test_the_index_is_the_source_s_strong_moments(
    wired: None, transcribed: uuid.UUID, factory: sessionmaker[Session]
) -> None:
    asset_tasks.detect_moments(transcribed)

    index = _index(factory, transcribed)
    gate = load_render_policy().originality
    assert len(index) >= gate.min_passages
    assert all(row.end_s - row.start_s <= float(gate.max_straight_run_s) for row in index)
    assert index[0].transcript_excerpt.startswith(("Wish your AI", "Security warning!"))
    assert not any("walk you through" in (row.transcript_excerpt or "") for row in index)


def test_the_cut_only_chooses_and_opens_on_the_best_moment(
    wired: None, template: str, transcribed: uuid.UUID, factory: sessionmaker[Session]
) -> None:
    asset_tasks.detect_moments(transcribed)
    best = _index(factory, transcribed)[0]

    outcome = clip_tasks.cut_asset(transcribed)

    assert outcome["cut"] is True
    pieces = _pieces(factory, outcome["clip_id"])
    assert pieces[0]["moment_id"] == str(best.id)
    assert pieces[0]["role"] == "HOOK"
    assert pieces[0]["why"] == best.reason
    gate = load_render_policy().originality
    spans = [(Decimal(p["start_s"]), Decimal(p["end_s"])) for p in pieces]
    total = sum((end - start for start, end in spans), Decimal(0))
    assert len(spans) >= gate.min_passages
    for start, end in spans:
        assert end - start <= gate.max_straight_run_s
        assert (end - start) / total <= gate.max_straight_share
    for index, (start, end) in enumerate(spans):
        for other_start, other_end in spans[:index]:
            # Further apart than the join gap, or the gate folds them into one.
            assert end + gate.join_gap_s <= other_start or other_end + gate.join_gap_s <= start
    # After the opener, the moments play in the order they were said.
    rest = [start for start, _ in spans[1:]]
    assert rest == sorted(rest)


def test_the_judge_rates_at_indexing_and_is_booked(
    wired: None, transcribed: uuid.UUID, factory: sessionmaker[Session]
) -> None:
    judge = _Judge(model_id="judge")
    asset_tasks.configure_content(llm=judge)

    asset_tasks.detect_moments(transcribed)

    assert judge.calls and judge.calls[0].purpose == "beat_judge"
    index = _index(factory, transcribed)
    assert "Judge 9/10 - line 1." in (index[0].reason or "")
    session = factory()
    try:
        assert session.scalars(select(Cost).where(Cost.asset_id == transcribed)).first()
    finally:
        session.close()


def test_a_judge_that_fails_leaves_the_detector_s_index(
    wired: None, transcribed: uuid.UUID, factory: sessionmaker[Session]
) -> None:
    asset_tasks.configure_content(
        llm=FakeLLMClient(fail_with=ProviderUnavailableError("ollama is not answering"))
    )

    asset_tasks.detect_moments(transcribed)

    index = _index(factory, transcribed)
    assert len(index) >= 3
    assert not any("Judge" in (row.reason or "") for row in index)
