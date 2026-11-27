"""The faster-whisper adapter, tested without faster-whisper (SPEC 23, Q9).

The package is optional, the weights are hundreds of megabytes and the GPU is
not present on every machine that runs this suite - so everything here drives
the adapter through a stub that answers exactly what the adapter asks of
faster-whisper. What that leaves untested is the decoder itself, which is not
ours; what it covers is every line that turns the decoder's answer into a
domain transcript, and every refusal.

The refusals are the reason this file is long. A missing package, weights that
will not load and a decoder that throws are three different things, and only one
of them is a statement about the media.
"""

from __future__ import annotations

import io
import math
import os
import sys
import tempfile
import types
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

import pytest

from cros.core.domain.enums import CostCategory
from cros.core.errors import ConfigurationError, ProviderError, ProviderUnavailableError
from cros.core.ports.transcription import TranscriptionRequest
from cros.infrastructure.fakes import InMemoryStorage
from cros.infrastructure.providers import whisper
from cros.infrastructure.providers.whisper import WhisperTranscriber

pytestmark = pytest.mark.unit

KEY = "assets/9f1c1f9e-0f5e-4f0a-9d3a-7c2b5f6a1e11/source.mp4"
PAYLOAD = b"\x00\x00\x00 ftypmp42" + b"pretend this decodes" * 50


# =============================================================================
# The stub, and what it records
# =============================================================================


@dataclass
class StubWord:
    start: float
    end: float
    word: str
    probability: float | None = 0.9


@dataclass
class StubSegment:
    start: float
    end: float
    text: str
    avg_logprob: float | None = -0.2
    #: ``None`` is the build of faster-whisper that ignores the flag, and the
    #: stub written before word timings existed. It is a real case, not a
    #: hypothetical one, so it is the default here.
    words: tuple[StubWord, ...] | None = None


@dataclass
class StubInfo:
    language: str = "en"
    language_probability: float = 0.98
    #: Deliberately longer than the last segment ends: the container's duration
    #: is not where the talking stopped, and that difference is the point.
    duration: float = 42.5


@dataclass
class StubModel:
    """Whatever the adapter asks of faster-whisper, and nothing else."""

    segments: tuple[StubSegment, ...] = ()
    info: StubInfo = field(default_factory=StubInfo)
    fail_with: Exception | None = None
    #: What the adapter handed over, recorded at the moment of the call - the
    #: staged file is gone by the time an assertion could look at it.
    seen_path: str | None = None
    seen_bytes: bytes | None = None
    seen_kwargs: dict[str, object] = field(default_factory=dict)

    def transcribe(
        self,
        audio: str,
        *,
        language: str | None,
        beam_size: int,
        vad_filter: bool,
        word_timestamps: bool,
        condition_on_previous_text: bool = True,
    ) -> tuple[Iterable[StubSegment], StubInfo]:
        self.seen_path = audio
        self.seen_bytes = Path(audio).read_bytes()
        self.seen_kwargs = {
            "language": language,
            "beam_size": beam_size,
            "vad_filter": vad_filter,
            "word_timestamps": word_timestamps,
            "condition_on_previous_text": condition_on_previous_text,
        }
        if self.fail_with is not None:
            raise self.fail_with
        # A generator, as faster-whisper returns: the work happens while it is
        # consumed, which is why the adapter consumes it inside its own guard.
        return (segment for segment in self.segments), self.info


SEGMENTS = (
    StubSegment(0.0, 4.0, " Welcome back to the show.", -0.1),
    StubSegment(4.5, 9.25, " Today we are talking about focus.", -0.5),
)


def _stored(payload: bytes = PAYLOAD) -> InMemoryStorage:
    store = InMemoryStorage()
    store.put(KEY, io.BytesIO(payload), content_type="video/mp4")
    return store


def _transcriber(model: StubModel, **kwargs: object) -> WhisperTranscriber:
    return WhisperTranscriber(storage=_stored(), model=model, **kwargs)  # type: ignore[arg-type]


# =============================================================================
# The mapping
# =============================================================================


def test_the_media_is_staged_from_storage_and_removed_afterwards() -> None:
    """The port carries a storage key, not a path: the worker that transcribes
    is not necessarily the process that downloaded."""
    model = StubModel(SEGMENTS)

    _transcriber(model).transcribe(TranscriptionRequest(storage_key=KEY))

    assert model.seen_bytes == PAYLOAD
    assert model.seen_path is not None
    assert model.seen_path.endswith(".mp4"), "the container extension is carried through"
    assert not os.path.exists(model.seen_path), "the staged file does not outlive the call"


def test_the_request_decides_the_decoding_options() -> None:
    model = StubModel(SEGMENTS)

    _transcriber(model).transcribe(
        TranscriptionRequest(storage_key=KEY, language="fr", beam_size=2, vad_filter=False)
    )

    assert model.seen_kwargs == {
        "language": "fr",
        "beam_size": 2,
        "vad_filter": False,
        # Not a request option, and asserted here beside the ones that are:
        # word timings are what the captions and the pause-trimming are built
        # on, so they are asked for on every call rather than configured on
        # some of them. A caller cannot turn them off, which is the point.
        "word_timestamps": True,
        # Also not a request option. Conditioned on its own previous output,
        # whisper kept the lowercase, unpunctuated style of one passage for
        # the rest of a 30-minute stream (6 sentence ends in 23,837 chars), so
        # no beat could start or end on a sentence. Each window alone came out
        # punctuated: 63 sentence ends in three minutes of the same audio.
        "condition_on_previous_text": False,
    }


def test_a_configured_language_is_used_when_the_request_names_none() -> None:
    """Auto-detect is a guess. Whisper labelled a minute of English narration
    ``fr`` at 0.61 on the first real run through this adapter - the words came
    out right and the label did not, and it is the label a downstream language
    filter would believe."""
    model = StubModel(SEGMENTS)

    _transcriber(model, language="en").transcribe(TranscriptionRequest(storage_key=KEY))

    assert model.seen_kwargs["language"] == "en"


def test_the_request_outranks_the_configured_language() -> None:
    """The default is for assets nobody said anything about. An asset someone
    did say something about is not overruled by a setting."""
    model = StubModel(SEGMENTS)

    _transcriber(model, language="en").transcribe(
        TranscriptionRequest(storage_key=KEY, language="de")
    )

    assert model.seen_kwargs["language"] == "de"


def test_with_neither_it_auto_detects() -> None:
    model = StubModel(SEGMENTS)

    _transcriber(model).transcribe(TranscriptionRequest(storage_key=KEY))

    assert model.seen_kwargs["language"] is None


def test_segments_carry_their_timings_and_text_without_the_tokeniser_space() -> None:
    call = _transcriber(StubModel(SEGMENTS)).transcribe(TranscriptionRequest(storage_key=KEY))

    segments = call.result.segments
    assert [(s.start_s, s.end_s) for s in segments] == [(0.0, 4.0), (4.5, 9.25)]
    assert [s.text for s in segments] == [
        "Welcome back to the show.",
        "Today we are talking about focus.",
    ]


def test_confidence_is_the_geometric_mean_of_the_token_probabilities() -> None:
    """``exp(avg_logprob)`` - how sure the decoder was of its own output, which
    is what the moment detector weighs it as."""
    call = _transcriber(StubModel(SEGMENTS)).transcribe(TranscriptionRequest(storage_key=KEY))

    first, second = call.result.segments
    assert first.confidence == pytest.approx(math.exp(-0.1))
    assert second.confidence == pytest.approx(math.exp(-0.5))
    assert first.confidence is not None and second.confidence is not None
    assert first.confidence > second.confidence


@pytest.mark.parametrize("reported", [None, float("nan"), float("inf")])
def test_a_segment_with_no_usable_logprob_reports_no_confidence(reported: float | None) -> None:
    """Absent, not zero. A zero would be read as "the decoder was certain this
    was wrong", and the detector's divisor would count a signal nobody sent."""
    model = StubModel((StubSegment(0.0, 4.0, "Hello.", reported),))

    call = _transcriber(model).transcribe(TranscriptionRequest(storage_key=KEY))

    assert call.result.segments[0].confidence is None


def test_the_duration_is_the_containers_not_the_end_of_the_last_sentence() -> None:
    """The transcript alone cannot supply this: it ends where the talking did.
    ``record_duration`` writes what comes back here."""
    call = _transcriber(StubModel(SEGMENTS)).transcribe(TranscriptionRequest(storage_key=KEY))

    assert call.result.duration_s == 42.5
    assert max(s.end_s for s in call.result.segments) == 9.25


def test_the_detected_language_and_its_probability_are_carried() -> None:
    model = StubModel(SEGMENTS, info=StubInfo(language="fr", language_probability=0.71))

    call = _transcriber(model).transcribe(TranscriptionRequest(storage_key=KEY))

    assert call.result.language == "fr"
    assert call.result.language_confidence == pytest.approx(0.71)


def test_a_pinned_language_reports_no_detection_confidence() -> None:
    """faster-whisper answers ``language_probability=1.0`` when it was told the
    language. That is true of what it did and false about the audio - nothing
    was detected - so it is reported as absent, the same as any other signal
    nobody actually produced."""
    model = StubModel(SEGMENTS, info=StubInfo(language="en", language_probability=1.0))

    call = _transcriber(model, language="en").transcribe(TranscriptionRequest(storage_key=KEY))

    assert call.result.language == "en"
    assert call.result.language_confidence is None


def test_a_detected_language_keeps_its_confidence() -> None:
    model = StubModel(SEGMENTS, info=StubInfo(language="fr", language_probability=0.61))

    call = _transcriber(model).transcribe(TranscriptionRequest(storage_key=KEY))

    assert call.result.language_confidence == pytest.approx(0.61)


def test_the_metadata_records_how_the_transcript_was_produced() -> None:
    model = StubModel(SEGMENTS)

    call = _transcriber(model, model_size="small", device="cuda").transcribe(
        TranscriptionRequest(storage_key=KEY)
    )

    metadata = call.result.metadata
    assert metadata["provider"] == "faster-whisper"
    assert metadata["model_size"] == "small"
    assert metadata["device"] == "cuda"
    assert metadata["language_requested"] == "auto"


# =============================================================================
# Identity and cost
# =============================================================================


def test_the_model_id_names_the_weights_and_their_quantisation() -> None:
    transcriber = WhisperTranscriber(model_size="large-v3", compute_type="int8_float16")

    assert transcriber.model_id == "faster-whisper/large-v3@int8_float16"


def test_the_device_is_not_part_of_the_model_id() -> None:
    """A transcript is cached on ``(asset, model_id)``. ``auto`` may pick a GPU
    today and a CPU tomorrow; that changes the speed, not the weights, and a key
    that flipped with it would pay for the same transcription twice."""
    on_gpu = WhisperTranscriber(model_size="medium", device="cuda", compute_type="int8")
    on_cpu = WhisperTranscriber(model_size="medium", device="cpu", compute_type="int8")

    assert on_gpu.model_id == on_cpu.model_id


def test_the_model_id_is_answerable_before_anything_is_loaded() -> None:
    """``transcribe_asset`` reads it first, to look for a cached transcript. If
    that required a loaded model, every cache hit would pay the load."""
    transcriber = WhisperTranscriber(model_size="medium")

    assert transcriber.model_id  # no storage, no model, no faster-whisper


def test_usage_is_free_but_counts_the_seconds() -> None:
    """Zero because this ran on hardware already paid for. The seconds are the
    unit a hosted API bills in, and what M7 would reconcile against."""
    call = _transcriber(StubModel(SEGMENTS)).transcribe(TranscriptionRequest(storage_key=KEY))

    assert call.usage.cost.is_zero
    assert call.usage.category is CostCategory.TRANSCRIPTION
    assert call.usage.units["audio_seconds"] == Decimal("42.5")
    assert call.usage.model == "faster-whisper/medium@int8"


# =============================================================================
# Refusals
# =============================================================================


def test_a_decoder_failure_is_a_provider_error_and_still_cleans_up() -> None:
    model = StubModel(SEGMENTS, fail_with=RuntimeError("CUDA out of memory"))

    with pytest.raises(ProviderError) as caught:
        _transcriber(model).transcribe(TranscriptionRequest(storage_key=KEY))

    assert "CUDA out of memory" in str(caught.value)
    assert not isinstance(caught.value, ProviderUnavailableError)
    assert model.seen_path is not None and not os.path.exists(model.seen_path)


def test_impossible_timings_are_refused_rather_than_repaired() -> None:
    """A clip cut from a span that ends before it starts is not recoverable by
    guessing which of the two numbers was meant."""
    model = StubModel((StubSegment(9.0, 4.0, "Backwards."),))

    with pytest.raises(ProviderError, match="impossible timings"):
        _transcriber(model).transcribe(TranscriptionRequest(storage_key=KEY))


def test_without_storage_it_refuses_before_loading_anything() -> None:
    transcriber = WhisperTranscriber(model=StubModel(SEGMENTS))  # type: ignore[arg-type]

    with pytest.raises(ConfigurationError, match="storage"):
        transcriber.transcribe(TranscriptionRequest(storage_key=KEY))


def test_a_missing_package_is_unavailability_not_a_failed_asset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``transcribe_asset`` re-raises this rather than failing the asset: an
    uninstalled model says nothing about the media."""
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    transcriber = WhisperTranscriber(storage=_stored())

    with pytest.raises(ProviderUnavailableError, match="not installed"):
        transcriber.transcribe(TranscriptionRequest(storage_key=KEY))


def test_weights_that_will_not_load_are_unavailability_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The GPU refusing a compute type is the same shape of problem as the
    package being absent, and the remediation names both."""

    def _explode(*_: object, **__: object) -> object:
        raise ValueError("unsupported compute type int8_float16 on this device")

    module = types.ModuleType("faster_whisper")
    module.WhisperModel = _explode  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "faster_whisper", module)
    transcriber = WhisperTranscriber(storage=_stored(), compute_type="int8_float16")

    with pytest.raises(ProviderUnavailableError, match="Cannot load"):
        transcriber.transcribe(TranscriptionRequest(storage_key=KEY))


def test_the_model_is_loaded_once_and_reused(monkeypatch: pytest.MonkeyPatch) -> None:
    """It is hundreds of megabytes. Loading it per asset would dominate the
    cost of transcribing a short one."""
    loads: list[dict[str, object]] = []
    stub = StubModel(SEGMENTS)

    def _build(name: str, **kwargs: object) -> StubModel:
        loads.append({"name": name, **kwargs})
        return stub

    module = types.ModuleType("faster_whisper")
    module.WhisperModel = _build  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "faster_whisper", module)
    transcriber = WhisperTranscriber(storage=_stored(), model_size="small", device="cpu")

    transcriber.transcribe(TranscriptionRequest(storage_key=KEY))
    transcriber.transcribe(TranscriptionRequest(storage_key=KEY))

    assert loads == [{"name": "small", "device": "cpu", "compute_type": "int8"}]


def test_a_key_that_is_not_in_storage_never_reaches_the_model() -> None:
    model = StubModel(SEGMENTS)

    with pytest.raises(ProviderError):
        _transcriber(model).transcribe(TranscriptionRequest(storage_key="assets/nothing/source"))

    assert model.seen_path is None


def test_a_key_without_an_extension_is_still_staged() -> None:
    """Nothing decides the container from its name - the decoder sniffs it. The
    suffix only keeps a temp file recognisable while a run is in flight."""
    store = InMemoryStorage()
    store.put("assets/x/source", io.BytesIO(PAYLOAD), content_type="video/mp4")
    model = StubModel(SEGMENTS)

    WhisperTranscriber(storage=store, model=model).transcribe(  # type: ignore[arg-type]
        TranscriptionRequest(storage_key="assets/x/source")
    )

    assert model.seen_path is not None and model.seen_path.endswith(".media")


@pytest.fixture(autouse=True)
def _no_leftovers() -> Iterator[None]:
    """Nothing here may leave a staged file behind, whatever it asserted."""
    before = set(Path(tempfile.gettempdir()).glob("cros-media-*"))
    yield
    leftovers = set(Path(tempfile.gettempdir()).glob("cros-media-*")) - before
    assert not leftovers, f"staged media outlived the test: {leftovers}"


# =============================================================================
# Silence
# =============================================================================


def test_a_file_with_no_audio_track_is_refused_in_those_words(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Found on a real file: 24MB of h264 with no AAC track beside it.

    faster-whisper hands the path to PyAV, which asks for stream ``audio=0``
    and raises ``IndexError: tuple index out of range``. The asset was
    terminally FAILED carrying that sentence - a perfectly ordinary silent
    video reported as an internal decoder fault. ``FAILED`` may well be the
    right outcome; "tuple index out of range" is never the right reason.
    """
    monkeypatch.setattr(whisper, "_has_audio", lambda path: False)
    model = StubModel(SEGMENTS)

    with pytest.raises(ProviderError, match="no audio track"):
        _transcriber(model).transcribe(TranscriptionRequest(storage_key=KEY))

    assert model.seen_path is None, "the decoder is never asked"


def test_the_staged_file_is_still_removed_when_it_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The refusal happens between staging and decoding, which is the one place
    an early return could leak a copy of the media onto the disk."""
    staged: list[str] = []
    monkeypatch.setattr(whisper, "_has_audio", lambda path: staged.append(path) or False)

    with pytest.raises(ProviderError):
        _transcriber(StubModel(SEGMENTS)).transcribe(TranscriptionRequest(storage_key=KEY))

    assert staged and not os.path.exists(staged[0])


def test_a_container_that_cannot_be_read_is_not_called_silent(tmp_path: Path) -> None:
    """Unknown is not "no audio". Mislabelling an unreadable file as silent
    would answer the wrong question with total confidence - and the decoder's
    own error is the one that says what is actually wrong."""
    junk = tmp_path / "not-a-video.mp4"
    junk.write_bytes(b"this is not a container")

    assert whisper._has_audio(str(junk)) is True
