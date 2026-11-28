"""A maker's campaign has its media work made on the maker's PC - and never worse for it.

Two halves. The routed adapters pick the local adapter or the remote one from
what the task bound, so a campaign with no maker runs exactly as before. And
the steps that quietly fall back to a lesser measurement when a scan fails do
**not** fall back when the reason is that the maker's PC is gone: a centred
crop because a laptop went to sleep would be a worse video nobody chose.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest

from cros.core.domain.enums import ContentType
from cros.core.errors import AgentOfflineError
from cros.core.policies import load_render_policy
from cros.core.ports.salience import SalienceRequest
from cros.core.ports.textscan import TextScanRequest
from cros.core.ports.transcription import TranscriptionRequest, TranscriptWord
from cros.core.render import SourceMedia, Span, TemplateSpec
from cros.infrastructure.remote import routing
from cros.infrastructure.remote.adapters import (
    RoutedLoudnessProbe,
    RoutedSalienceScanner,
    RoutedTextScanner,
    RoutedTranscriber,
    RoutedVideoRenderer,
)
from cros.infrastructure.workers import clip_tasks

POLICY = load_render_policy()
SOURCE = SourceMedia(
    storage_key="assets/a/source.mp4",
    duration_s=Decimal("120"),
    media_type="video/mp4",
    width=1920,
    height=1080,
)
SPAN = Span(start_s=Decimal("0"), end_s=Decimal("10"))


class Recorder:
    """Stands in for any adapter: says who it is and remembers what it was asked."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[str] = []
        self.model_id = self.probe_id = self.detector_id = self.renderer_id = name

    def _answer(self, method: str) -> str:
        self.calls.append(method)
        return self.name

    def transcribe(self, request: Any) -> str:
        return self._answer("transcribe")

    def envelope(self, storage_key: str, *, start_s: Decimal, end_s: Decimal) -> str:
        return self._answer("envelope")

    def scan(self, request: Any) -> str:
        return self._answer("scan")

    def render(self, request: Any) -> str:
        return self._answer("render")

    def probe(self, storage_key: str) -> str:
        return self._answer("probe")


class Gone:
    """A remote adapter whose PC has gone: every call is AgentOfflineError."""

    def __getattr__(self, name: str) -> Any:
        def offline(*_args: Any, **_kwargs: Any) -> Any:
            raise AgentOfflineError("Sami's PC is offline.")

        return offline


def _each_routed(
    local: Recorder, remote: Any
) -> list[tuple[Any, str, tuple[Any, ...], dict[str, Any]]]:
    request = TranscriptionRequest(storage_key="k")
    salience = SalienceRequest(
        storage_key="k",
        start_s=Decimal("0"),
        end_s=Decimal("1"),
        samples_per_second=Decimal("2"),
        window_ratio=Decimal("0.5"),
    )
    text = TextScanRequest(storage_key="k", start_s=Decimal("0"), end_s=Decimal("1"), frames=3)
    span = {"start_s": Decimal("0"), "end_s": Decimal("1")}
    return [
        (RoutedTranscriber(local, remote), "transcribe", (request,), {}),
        (RoutedLoudnessProbe(local, remote), "envelope", ("k",), span),
        (RoutedSalienceScanner(local, remote), "scan", (salience,), {}),
        (RoutedTextScanner(local, remote), "scan", (text,), {}),
        (RoutedVideoRenderer(local, remote), "render", (object(),), {}),
        (RoutedVideoRenderer(local, remote), "probe", ("k",), {}),
    ]


def test_with_nothing_bound_every_routed_adapter_runs_here() -> None:
    local, remote = Recorder("local"), Recorder("remote")

    for adapter, method, args, kwargs in _each_routed(local, remote):
        assert getattr(adapter, method)(*args, **kwargs) == "local"
    assert remote.calls == []


def test_with_a_pc_bound_every_routed_adapter_runs_there() -> None:
    local, remote = Recorder("local"), Recorder("remote")

    with routing.bound(uuid.uuid4()):
        for adapter, method, args, kwargs in _each_routed(local, remote):
            assert getattr(adapter, method)(*args, **kwargs) == "remote"
    assert local.calls == []
    assert routing.bound_agent.get() is None, "the binding ends with the block"


def test_with_the_makers_pc_offline_nothing_runs_anywhere() -> None:
    """Not here either: a maker's video made on the boss's PC is the very thing
    the maker was given a PC for, and a silent fallback would hide that his
    machine never answered."""
    local, remote = Recorder("local"), Recorder("remote")

    with routing.bound(routing.Offline("Sami's PC is offline.")):
        for adapter, method, args, kwargs in _each_routed(local, remote):
            with pytest.raises(AgentOfflineError, match="Sami's PC"):
                getattr(adapter, method)(*args, **kwargs)
    assert local.calls == [] and remote.calls == []


def test_a_routed_adapter_answers_to_the_local_adapters_name() -> None:
    """Costs and audit rows name the adapter that did the work; the PC runs
    the same one."""
    local = Recorder("faster-whisper:medium")

    assert RoutedTranscriber(local, Recorder("x")).model_id == "faster-whisper:medium"
    assert RoutedVideoRenderer(local, Recorder("x")).renderer_id == "faster-whisper:medium"


# =============================================================================
# No silent fallback when the PC is gone
# =============================================================================


def _template(**kwargs: object) -> TemplateSpec:
    defaults: dict[str, object] = {
        "content_type": ContentType.CREATIVE_CLIP,
        "width": 1080,
        "height": 1920,
    }
    defaults.update(kwargs)
    return TemplateSpec(**defaults)  # type: ignore[arg-type]


def test_a_crop_scan_lost_to_an_offline_pc_stops_the_clip() -> None:
    with pytest.raises(AgentOfflineError):
        clip_tasks._crop_path_for(
            SOURCE,
            span=SPAN,
            template=_template(fit="CROP", follow_picture=True),
            scanner=Gone(),
            policy=POLICY,
        )


def test_a_text_scan_lost_to_an_offline_pc_stops_the_clip() -> None:
    with pytest.raises(AgentOfflineError):
        clip_tasks._text_runs_for(
            SOURCE, span=SPAN, template=_template(fit="CROP"), text=Gone(), policy=POLICY
        )


def test_a_loudness_probe_lost_to_an_offline_pc_stops_the_clip() -> None:
    words = (TranscriptWord(start_s=1.0, end_s=1.4, text="go"),)
    with pytest.raises(AgentOfflineError):
        clip_tasks._zoom_path_for(
            SOURCE,
            span=Span(start_s=Decimal("0"), end_s=Decimal("30")),
            loudness=Gone(),
            policy=POLICY,
            words=words,
        )


def test_a_source_probe_lost_to_an_offline_pc_stops_the_clip() -> None:
    with pytest.raises(AgentOfflineError):
        clip_tasks._measure_source(Gone(), SOURCE)


def test_the_moment_detector_does_not_fall_back_to_the_transcript_when_the_pc_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from cros.core.policies import load_content_policy
    from cros.core.ports.transcription import Transcript
    from cros.infrastructure.workers import asset_tasks

    monkeypatch.setattr(asset_tasks, "_loudness", Gone())
    asset = SimpleNamespace(id=uuid.uuid4(), storage_key="assets/a/source.mp4", duration_s=90.0)
    transcript = Transcript(segments=(), language="en", model="m", duration_s=90.0)

    with pytest.raises(AgentOfflineError):
        asset_tasks._detect(
            asset,  # type: ignore[arg-type]
            transcript,
            policy=load_content_policy(),
            constraints=None,
            book=False,
        )


# =============================================================================
# The worker binds the PC for one task and lets go after it
# =============================================================================


def test_the_worker_binds_a_makers_task_for_its_run_and_only_its_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from cros.infrastructure.workers import celery_app as app_module

    pc = uuid.uuid4()
    asked: list[tuple[str, Any]] = []

    def binding_for_task(name: str, args: Any, kwargs: Any) -> uuid.UUID:
        asked.append((name, list(args)))
        return pc

    monkeypatch.setattr(routing, "binding_for_task", binding_for_task)
    task = SimpleNamespace(name="cros.critical.advance_asset")

    app_module._bind_maker_pc(task_id="t-1", task=task, args=["a-1"], kwargs={})
    assert routing.bound_agent.get() == pc
    app_module._unbind_maker_pc(task_id="t-1")
    assert routing.bound_agent.get() is None
    assert asked == [("cros.critical.advance_asset", ["a-1"])]


def test_a_task_that_is_not_media_work_is_never_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from cros.infrastructure.workers import celery_app as app_module

    monkeypatch.setattr(routing, "binding_for_task", lambda *_: pytest.fail("asked"))

    app_module._bind_maker_pc(
        task_id="t-2", task=SimpleNamespace(name="cros.critical.parse_campaign"), args=["c"]
    )
    assert routing.bound_agent.get() is None


def test_a_failed_lookup_binds_offline_not_here(monkeypatch: pytest.MonkeyPatch) -> None:
    """Here would be the silent fallback: a maker's video made on the boss's PC."""
    from types import SimpleNamespace

    from cros.infrastructure.workers import celery_app as app_module

    def broken(*_args: Any) -> None:
        raise RuntimeError("database gone")

    monkeypatch.setattr(routing, "binding_for_task", broken)

    app_module._bind_maker_pc(
        task_id="t-3", task=SimpleNamespace(name="cros.critical.generate_clip"), args=["k"]
    )
    try:
        assert isinstance(routing.bound_agent.get(), routing.Offline)
    finally:
        app_module._unbind_maker_pc(task_id="t-3")


def test_celery_routes_a_makers_task_through_the_router(monkeypatch: pytest.MonkeyPatch) -> None:
    from cros.infrastructure.workers.celery_app import celery_app

    monkeypatch.setattr(
        routing,
        "maker_for_task",
        lambda name, args, kwargs: uuid.uuid4() if args == ["maker-asset"] else None,
    )
    router = celery_app.amqp.router

    def queue_of(args: list[str]) -> str:
        route = router.route({}, "cros.critical.advance_asset", args, {})
        return str(route["queue"].name)

    assert queue_of(["maker-asset"]) == routing.REMOTE_QUEUE
    assert queue_of(["boss-asset"]) == "cros.critical"
