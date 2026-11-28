"""What crosses the wire to a maker's PC comes back as the same value it left as."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest

from cros.agent import wire
from cros.core.domain.enums import ContentType, CostCategory
from cros.core.ports.salience import SalienceRequest, SalienceSample, SalienceScan
from cros.core.ports.textscan import TextScan, TextScanRequest
from cros.core.ports.transcription import Transcript, TranscriptionRequest, TranscriptSegment
from cros.core.ports.usage import Money, ProviderCall, Usage
from cros.core.ports.video import RenderedClip, RenderRequest
from cros.core.render.dynamics import LoudnessEnvelope
from cros.core.render.models import (
    Assemble,
    CaptionCue,
    CueWord,
    Cut,
    FitMode,
    MediaProbe,
    NormaliseAudio,
    Overlay,
    Position,
    Reframe,
    RenderPlan,
)
from cros.core.render.textguard import TextRun


def _usage() -> Usage:
    return Usage(
        provider="ffmpeg",
        category=CostCategory.OTHER,
        cost=Money(Decimal("0.0125"), "EUR"),
        units={"frames": 48, "seconds": Decimal("1.5")},
        latency_ms=812,
    )


def _probe() -> MediaProbe:
    return MediaProbe(
        duration_s=Decimal("31.533"),
        width=1080,
        height=1920,
        size_bytes=4_812_331,
        has_audio=True,
        video_codec="h264",
        audio_codec="aac",
        fps=Decimal("29.97"),
    )


def _plan() -> RenderPlan:
    cuts = (
        Cut(source_storage_key="sources/a.mp4", start_s=Decimal("10.500"), end_s=Decimal("18.000")),
        Cut(source_storage_key="sources/b.mp4", start_s=Decimal("3.250"), end_s=Decimal("9.000")),
    )
    return RenderPlan(
        cuts=cuts,
        content_type=ContentType.CREATIVE_CLIP,
        width=1080,
        height=1920,
        fps=30,
        ops=(
            Assemble(cuts=cuts),
            Reframe(width=1080, height=1920, fit=FitMode.BLUR, background="#000000"),
            Overlay(
                storage_key="brand/mark.png",
                position=Position.TOP,
                scale_ratio=Decimal("0.180"),
                opacity=Decimal("0.850"),
            ),
            NormaliseAudio(target_lufs=Decimal("-14.0")),
        ),
        template_name="edit",
        template_version=1,
        renderer_version="ffmpeg-1.0",
    )


def _cues() -> tuple[CaptionCue, ...]:
    return (
        CaptionCue(
            start_s=Decimal("0.000"),
            end_s=Decimal("1.200"),
            text="the whole point",
            words=(
                CueWord(start_s=Decimal("0.000"), end_s=Decimal("0.300"), text="the"),
                CueWord(start_s=Decimal("0.300"), end_s=Decimal("0.700"), text="whole"),
            ),
        ),
    )


#: One realistic request per kind, as the keyword arguments the adapter takes.
REQUESTS: dict[str, dict[str, Any]] = {
    wire.TRANSCRIBE: {"request": TranscriptionRequest(storage_key="sources/a.mp4", language="fr")},
    wire.LOUDNESS: {
        "storage_key": "sources/a.mp4",
        "start_s": Decimal("12.040"),
        "end_s": Decimal("45.000"),
    },
    wire.SALIENCE: {
        "request": SalienceRequest(
            storage_key="sources/a.mp4",
            start_s=Decimal("1.0"),
            end_s=Decimal("9.5"),
            samples_per_second=Decimal("2"),
            window_ratio=Decimal("0.5625"),
        )
    },
    wire.TEXTSCAN: {
        "request": TextScanRequest(
            storage_key="sources/a.mp4", start_s=Decimal("1.0"), end_s=Decimal("9.5"), frames=5
        )
    },
    wire.RENDER: {
        "request": RenderRequest(
            plan=_plan(),
            output_key="clips/c1.mp4",
            captions=_cues(),
            metadata={"campaign_id": "c", "clip_id": "k"},
        )
    },
    wire.PROBE: {"storage_key": "clips/c1.mp4"},
}

#: One realistic answer per kind.
RESULTS: dict[str, ProviderCall[Any]] = {
    wire.TRANSCRIBE: ProviderCall(
        result=Transcript(
            segments=(
                TranscriptSegment(start_s=0.0, end_s=2.5, text="Bonjour à tous."),
                TranscriptSegment(start_s=2.5, end_s=4.75, text="On commence."),
            ),
            language="fr",
            model="large-v3",
            duration_s=4.75,
            language_confidence=0.98,
        ),
        usage=_usage(),
        raw={"device": "cuda"},
    ),
    wire.LOUDNESS: ProviderCall(
        result=LoudnessEnvelope(
            levels=(Decimal("-23.5"), Decimal("-91.0"), Decimal("-18.25")),
            start_s=Decimal("12.040"),
            window_s=Decimal("0.050"),
        ),
        usage=_usage(),
    ),
    wire.SALIENCE: ProviderCall(
        result=SalienceScan(
            samples=(
                SalienceSample(at_s=Decimal("1.0"), centre_x=Decimal("0.41"), share=Decimal("0.7")),
            ),
            detector_id="yunet-1",
            start_s=Decimal("1.0"),
            end_s=Decimal("9.5"),
        ),
        usage=_usage(),
    ),
    wire.TEXTSCAN: ProviderCall(
        result=TextScan(
            runs=(TextRun(left=Decimal("0.1"), right=Decimal("0.35")),),
            detector_id="edges-1",
            start_s=Decimal("1.0"),
            end_s=Decimal("9.5"),
        ),
        usage=_usage(),
    ),
    wire.RENDER: ProviderCall(
        result=RenderedClip(storage_key="clips/c1.mp4", checksum_sha256="ab" * 32, probe=_probe()),
        usage=_usage(),
    ),
    wire.PROBE: ProviderCall(result=_probe(), usage=_usage()),
}


def test_every_kind_has_a_request_and_a_result_here() -> None:
    assert set(wire.KINDS) == set(REQUESTS) == set(RESULTS)


@pytest.mark.parametrize("kind", sorted(REQUESTS))
def test_a_request_survives_the_trip(kind: str) -> None:
    sent = wire.encode_request(kind, **REQUESTS[kind])
    # Through real JSON, the way it travels: a payload that only survived
    # Python's own dicts would fail on the first real call.
    received = wire.decode_request(kind, json.loads(json.dumps(sent)))

    assert received == REQUESTS[kind]


@pytest.mark.parametrize("kind", sorted(RESULTS))
def test_a_result_survives_the_trip(kind: str) -> None:
    sent = wire.encode_result(kind, RESULTS[kind])
    received = wire.decode_result(kind, json.loads(json.dumps(sent)))

    assert received == RESULTS[kind]


def test_exact_values_stay_exact() -> None:
    """A Decimal that came back as a float would move a cut by a frame."""
    sent = json.loads(json.dumps(wire.encode_request(wire.LOUDNESS, **REQUESTS[wire.LOUDNESS])))
    received = wire.decode_request(wire.LOUDNESS, sent)

    assert isinstance(received["start_s"], Decimal)
    assert str(received["start_s"]) == "12.040"
    usage = wire.decode_result(
        wire.PROBE, json.loads(json.dumps(wire.encode_result(wire.PROBE, RESULTS[wire.PROBE])))
    ).usage
    assert usage.cost == Money(Decimal("0.0125"), "EUR")
    assert usage.cost.currency == "EUR"


def test_tuples_come_back_as_tuples() -> None:
    sent = json.loads(json.dumps(wire.encode_result(wire.LOUDNESS, RESULTS[wire.LOUDNESS])))
    levels = wire.decode_result(wire.LOUDNESS, sent).result.levels

    assert isinstance(levels, tuple)


def test_the_plan_is_the_same_plan_after_the_trip() -> None:
    sent = json.loads(json.dumps(wire.encode_request(wire.RENDER, **REQUESTS[wire.RENDER])))
    plan = wire.decode_request(wire.RENDER, sent)["request"].plan

    assert plan == _plan()
    assert [op.kind for op in plan.ops] == [op.kind for op in _plan().ops]


def test_an_unknown_kind_is_refused() -> None:
    with pytest.raises(ValueError, match="unknown"):
        wire.encode_request("delete_everything", storage_key="k")
    with pytest.raises(ValueError, match="unknown"):
        wire.decode_result("delete_everything", {})


def test_a_payload_with_a_field_nobody_sent_is_refused() -> None:
    """Strict: a newer agent and an older server disagreeing is a refusal, not
    a field silently dropped on the floor."""
    sent = json.loads(json.dumps(wire.encode_request(wire.TRANSCRIBE, **REQUESTS[wire.TRANSCRIBE])))
    sent["request"]["temperature"] = 0.2

    with pytest.raises(ValueError, match="temperature"):
        wire.decode_request(wire.TRANSCRIBE, sent)

    answer = json.loads(json.dumps(wire.encode_result(wire.PROBE, RESULTS[wire.PROBE])))
    answer["result"]["bitrate"] = 1

    with pytest.raises(ValueError, match="bitrate"):
        wire.decode_result(wire.PROBE, answer)


def test_a_request_missing_an_argument_is_refused() -> None:
    with pytest.raises(ValueError):
        wire.encode_request(wire.LOUDNESS, storage_key="k")
