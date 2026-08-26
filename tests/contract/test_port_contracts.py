"""Port contract tests (SPEC 35: contract tests, SPEC 36: mock-first).

One suite, parameterised over implementations. A real adapter is added to the
same parameter list as the fake it replaces and must pass the same assertions
unchanged - the HTTPS fetcher and the faster-whisper transcriber both run here,
each with the one thing it cannot have in a unit test stubbed out (the network,
the decoder) and everything else real. That is what makes "replaceable
provider" (SPEC 37) a verified property rather than an aspiration.

These are behavioural tests, not call assertions. A test that only checks
"``publish`` was called once" proves the test matches itself and nothing more.
"""

from __future__ import annotations

import hashlib
import io
import itertools
import json
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from cros.campaign.parsing import LLMBriefParser
from cros.core.domain.enums import ContentType, CostCategory, PublishMode
from cros.core.domain.rules_spec import RulesSpec
from cros.core.errors import (
    ProviderError,
    ProviderUnavailableError,
    UnsupportedCapabilityError,
)
from cros.core.ports.campaign_source import RawCampaign
from cros.core.ports.llm import LLMClient, LLMMessage, LLMRequest
from cros.core.ports.measurement import MetricsProvider, PayoutProvider
from cros.core.ports.media_fetch import FetchRequest
from cros.core.ports.media_generation import AvatarRequest, VoiceRequest
from cros.core.ports.notification import ActionButton, OutboundMessage
from cros.core.ports.publisher import Publisher, PublishRequest
from cros.core.ports.transcription import TranscriptionRequest
from cros.core.ports.video import RenderRequest
from cros.core.render.models import (
    BurnCaptions,
    Cut,
    FitMode,
    Position,
    Reframe,
    RenderPlan,
    Trim,
)
from cros.core.services.idempotency import content_hash, publish_key
from cros.infrastructure.fakes import (
    FakeAssistedPublisher,
    FakeAvatarClient,
    FakeBriefParser,
    FakeLLMClient,
    FakeMediaFetcher,
    FakeMetricsProvider,
    FakeNotificationProvider,
    FakeOfficialPublisher,
    FakeTranscriptionClient,
    FakeUnsupportedPublisher,
    FakeVideoRenderer,
    FakeVoiceClient,
    InMemoryStorage,
)
from cros.infrastructure.measurement import ManualMetricsProvider, ManualPayoutProvider
from cros.infrastructure.media import HttpMediaFetcher
from cros.infrastructure.providers import WhisperTranscriber
from cros.infrastructure.publishing import AssistedPublisher
from cros.infrastructure.telegram import BotApi, TelegramNotificationProvider

pytestmark = pytest.mark.contract


# =============================================================================
# StorageProvider
# =============================================================================

STORAGE_IMPLEMENTATIONS = [pytest.param(InMemoryStorage, id="in-memory")]


@pytest.fixture(params=STORAGE_IMPLEMENTATIONS)
def storage_impl(request: pytest.FixtureRequest) -> Any:
    return request.param()


class TestStorageContract:
    def test_put_then_get_round_trips(self, storage_impl: Any) -> None:
        payload = b"video-bytes"
        storage_impl.put("clips/a.mp4", io.BytesIO(payload), content_type="video/mp4")
        assert storage_impl.get("clips/a.mp4").read() == payload

    def test_put_returns_sha256_of_the_stored_bytes(self, storage_impl: Any) -> None:
        """QC and dedup both depend on this digest being of the real content."""
        import hashlib

        payload = b"video-bytes"
        stored = storage_impl.put("clips/a.mp4", io.BytesIO(payload), content_type="video/mp4")
        assert stored.checksum_sha256 == hashlib.sha256(payload).hexdigest()
        assert stored.size_bytes == len(payload)

    def test_identical_content_yields_identical_checksum(self, storage_impl: Any) -> None:
        a = storage_impl.put("x/1.mp4", io.BytesIO(b"same"), content_type="video/mp4")
        b = storage_impl.put("x/2.mp4", io.BytesIO(b"same"), content_type="video/mp4")
        assert a.checksum_sha256 == b.checksum_sha256

    def test_exists_and_delete(self, storage_impl: Any) -> None:
        storage_impl.put("k", io.BytesIO(b"v"), content_type="text/plain")
        assert storage_impl.exists("k")
        storage_impl.delete("k")
        assert not storage_impl.exists("k")

    def test_delete_is_idempotent(self, storage_impl: Any) -> None:
        storage_impl.delete("never-existed")  # must not raise

    def test_missing_object_raises(self, storage_impl: Any) -> None:
        with pytest.raises(ProviderError):
            storage_impl.get("nope")

    def test_presigned_url_is_time_limited(self, storage_impl: Any) -> None:
        """Never a permanent public link (SPEC 39)."""
        storage_impl.put("k", io.BytesIO(b"v"), content_type="text/plain")
        url = storage_impl.presigned_url("k", ttl_seconds=60)
        assert "60" in url

    def test_list_keys_filters_by_prefix(self, storage_impl: Any) -> None:
        for key in ("a/1", "a/2", "b/1"):
            storage_impl.put(key, io.BytesIO(b"v"), content_type="text/plain")
        assert storage_impl.list_keys("a/") == ["a/1", "a/2"]


# =============================================================================
# LLMClient
# =============================================================================


class TestLLMContract:
    def test_returns_result_and_usage(self) -> None:
        """Cost accounting is part of the contract, not an afterthought (SPEC 34)."""
        client = FakeLLMClient().queue_response("verdict: APPROVE")
        call = client.complete(
            LLMRequest(messages=(LLMMessage("user", "classify this"),), purpose="ethical_gate")
        )
        assert call.result.text == "verdict: APPROVE"
        assert call.usage.cost.amount > 0
        assert call.usage.provider_request_id is not None

    def test_model_id_is_exposed_for_audit(self) -> None:
        """Persisted with every decision so a policy change can target a re-review."""
        assert FakeLLMClient(model_id="m-1").model_id == "m-1"

    def test_temperature_defaults_to_zero(self) -> None:
        """A gate that classifies the same brief differently twice is not a gate."""
        assert LLMRequest(messages=(LLMMessage("user", "x"),)).temperature == 0.0

    def test_empty_message_list_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            LLMRequest(messages=())

    def test_truncated_response_is_detectable(self) -> None:
        """An incomplete decision must be refusable by the caller."""
        client = FakeLLMClient().queue_response("part", finish_reason="length")
        call = client.complete(LLMRequest(messages=(LLMMessage("user", "x"),)))
        assert call.result.was_truncated

    def test_provider_failure_raises_rather_than_defaulting(self) -> None:
        """SPEC 49: a failure must never become a permissive default."""
        client = FakeLLMClient()  # nothing queued
        with pytest.raises(ProviderError):
            client.complete(LLMRequest(messages=(LLMMessage("user", "x"),)))

    def test_the_shipped_adapter_satisfies_the_port(self) -> None:
        """The fake is not the only implementation any more.

        A structural check rather than a behavioural one - the real adapter's
        behaviour is pinned in ``tests/unit/test_anthropic_llm.py``, against a
        stubbed transport. What this asserts is the thing a suite that only
        ever ran against a fake cannot: that the object the worker actually
        wires in is shaped like the port the domain calls.
        """
        from cros.infrastructure.providers.anthropic_llm import AnthropicLLMClient

        client = AnthropicLLMClient("test-key", client=object())
        assert isinstance(client, LLMClient)
        assert client.model_id


# =============================================================================
# BriefParser
#
# The first port with two implementations. The fake and the real LLM-backed
# parser are held to identical assertions, which is the point of the exercise:
# a test suite that only ever ran against a fake proves the fake works.
# =============================================================================


def _fake_parser(spec: RulesSpec) -> Any:
    return FakeBriefParser(spec_factory=lambda _campaign: spec)


def _llm_parser(spec: RulesSpec) -> Any:
    llm = FakeLLMClient()
    llm.queue_json(spec.model_dump(mode="json"))
    return LLMBriefParser(llm)


PARSER_BUILDERS = [
    pytest.param(_fake_parser, id="fake"),
    pytest.param(_llm_parser, id="llm-backed"),
]


def _campaign(brief: str = "Clip our podcast. We pay $2 per 1000 views.") -> RawCampaign:
    return RawCampaign(
        source="test-source",
        external_id="ext-1",
        url="https://example.invalid/c/1",
        title="A campaign",
        raw_brief=brief,
        discovered_at=datetime(2026, 1, 15, tzinfo=UTC),
        advertiser="Acme",
    )


@pytest.mark.parametrize("build", PARSER_BUILDERS)
class TestBriefParserContract:
    def test_returns_a_spec_with_its_usage(self, build: Any) -> None:
        spec = RulesSpec(advertiser="Acme")
        call = build(spec).parse(_campaign())

        assert call.result.rules == spec
        assert call.usage is not None

    def test_content_hash_identifies_the_brief(self, build: Any) -> None:
        """The hash is what stops a rediscovered campaign being billed twice."""
        campaign = _campaign()
        result = build(RulesSpec()).parse(campaign).result
        assert result.content_hash == content_hash(campaign.raw_brief)

    def test_reformatted_whitespace_is_the_same_brief(self, build: Any) -> None:
        original = build(RulesSpec()).parse(_campaign("Pay $2 per 1000 views.")).result
        rewrapped = build(RulesSpec()).parse(_campaign("Pay $2\n  per 1000   views.")).result
        assert original.content_hash == rewrapped.content_hash

    def test_parser_version_is_reported_and_stable(self, build: Any) -> None:
        """Recorded on every spec so an old decision stays explainable."""
        parser = build(RulesSpec())
        assert parser.parser_version
        assert parser.parse(_campaign()).result.parser_version == parser.parser_version


class TestBriefParserFailureContract:
    """An answer that does not validate must raise, never degrade to a default.

    An empty ``RulesSpec`` is not a neutral fallback: downstream it reads as
    "the brief imposed no constraints", which is the most permissive reading
    available of a brief nobody could read.
    """

    def test_fake_parser_raises_on_invalid_output(self) -> None:
        with pytest.raises(ProviderError):
            FakeBriefParser(fail_validation=True).parse(_campaign())

    def test_llm_parser_raises_on_non_json(self) -> None:
        llm = FakeLLMClient()
        llm.queue_response("Sure! Here is the campaign: it pays well.")
        with pytest.raises(ProviderError, match="JSON object"):
            LLMBriefParser(llm).parse(_campaign())

    def test_llm_parser_raises_on_schema_violation(self) -> None:
        llm = FakeLLMClient()
        llm.queue_json({"payout": {"model_type": "PAY_IN_EXPOSURE"}})
        with pytest.raises(ProviderError, match="does not validate"):
            LLMBriefParser(llm).parse(_campaign())

    def test_llm_parser_raises_on_a_truncated_answer(self) -> None:
        """Half a spec is a spec with constraints silently missing."""
        llm = FakeLLMClient()
        llm.queue_response('{"payout": {', finish_reason="length")
        with pytest.raises(ProviderError, match="cut off"):
            LLMBriefParser(llm).parse(_campaign())

    def test_llm_parser_asks_for_the_rules_spec_schema(self) -> None:
        llm = FakeLLMClient()
        llm.queue_json(RulesSpec().model_dump(mode="json"))
        LLMBriefParser(llm).parse(_campaign())

        request = llm.calls[0]
        assert request.temperature == 0.0
        assert request.json_schema == RulesSpec.model_json_schema()


# =============================================================================
# TranscriptionClient
# =============================================================================


_TRANSCRIBE_KEY = "assets/talk/source.mp4"
_TRANSCRIBE_BYTES = b"\x00\x00\x00 ftypmp42 and some audio"


def _fake_transcriber() -> FakeTranscriptionClient:
    return FakeTranscriptionClient()


def _whisper_transcriber() -> WhisperTranscriber:
    """The real adapter, driven through a stubbed decoder.

    The same arrangement as ``_http_fetcher`` below: faster-whisper is optional
    and its weights are hundreds of megabytes, so the decoder is stubbed the way
    the network is stubbed there. Everything between the port and the decoder -
    staging the media out of storage, mapping segments, deriving the confidence,
    counting the seconds - is the real adapter under test.
    """
    storage = InMemoryStorage()
    storage.put(_TRANSCRIBE_KEY, io.BytesIO(_TRANSCRIBE_BYTES), content_type="video/mp4")
    segments = (
        SimpleNamespace(start=0.0, end=2.5, text=" A stubbed decoding.", avg_logprob=-0.11),
        SimpleNamespace(start=2.5, end=6.0, text=" It lets the contract run.", avg_logprob=-0.2),
    )
    info = SimpleNamespace(language="en", language_probability=0.99, duration=6.0)
    model = SimpleNamespace(transcribe=lambda audio, **_: (iter(segments), info))
    return WhisperTranscriber(storage=storage, model=model)


@pytest.mark.parametrize(
    "build", [_fake_transcriber, _whisper_transcriber], ids=["fake", "whisper"]
)
class TestTranscriptionContract:
    def test_segments_are_ordered_and_timed(self, build: Any) -> None:
        call = build().transcribe(TranscriptionRequest(storage_key=_TRANSCRIBE_KEY))
        segments = call.result.segments
        assert segments
        for segment in segments:
            assert segment.end_s > segment.start_s
        for previous, following in itertools.pairwise(segments):
            assert following.start_s >= previous.start_s

    def test_full_text_is_derived_from_segments(self, build: Any) -> None:
        call = build().transcribe(TranscriptionRequest(storage_key=_TRANSCRIBE_KEY))
        for segment in call.result.segments:
            assert segment.text.strip() in call.result.text

    def test_the_transcript_names_the_model_that_produced_it(self, build: Any) -> None:
        """It is half of the cache key: ``(asset, model_id)`` is what stops the
        same asset being transcribed twice, and what makes a model change
        transcribe it again."""
        client = build()
        call = client.transcribe(TranscriptionRequest(storage_key=_TRANSCRIBE_KEY))
        assert client.model_id
        assert call.result.model == client.model_id

    def test_the_duration_covers_every_segment(self, build: Any) -> None:
        """``record_duration`` writes it, and M4 seeks inside it."""
        call = build().transcribe(TranscriptionRequest(storage_key=_TRANSCRIBE_KEY))
        assert call.result.duration_s >= max(s.end_s for s in call.result.segments)

    def test_a_reported_confidence_is_a_probability(self, build: Any) -> None:
        """And an unreported one is ``None``, never zero - the detector divides
        by the weights of the signals it actually has."""
        call = build().transcribe(TranscriptionRequest(storage_key=_TRANSCRIBE_KEY))
        for segment in call.result.segments:
            assert segment.confidence is None or 0.0 <= segment.confidence <= 1.0

    def test_usage_counts_the_audio_it_was_billed_for(self, build: Any) -> None:
        """Zero cost locally; the seconds are the unit a hosted API bills in."""
        call = build().transcribe(TranscriptionRequest(storage_key=_TRANSCRIBE_KEY))
        assert call.usage.category is CostCategory.TRANSCRIPTION
        assert call.usage.units["audio_seconds"] > 0


class TestTranscriptSegments:
    def test_negative_timings_are_rejected(self) -> None:
        from cros.core.ports.transcription import TranscriptSegment

        with pytest.raises(ValueError):
            TranscriptSegment(-1.0, 2.0, "x")
        with pytest.raises(ValueError):
            TranscriptSegment(3.0, 2.0, "x")


# =============================================================================
# MediaFetcher
#
# Two implementations, one suite. ``HttpMediaFetcher`` is driven through a mock
# transport with a resolver that answers a public address, so the contract runs
# against the real adapter without a network. Its safety behaviour - address
# pinning, redirect revalidation, the byte ceiling - is where it differs from
# the fake by design, and lives in ``tests/security/test_media_fetch.py``.
# =============================================================================

_FETCH_URL = "https://media.example.com/talk.mp4"
_FETCH_BYTES = b"\x00\x00\x00 ftypmp42 and some payload"


def _public_resolver(host: str, port: int, **_: object) -> list[tuple]:
    return [(2, 1, 6, "", ("93.184.216.34", port))]


def _http_fetcher() -> HttpMediaFetcher:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_FETCH_BYTES, headers={"content-type": "video/mp4"})

    return HttpMediaFetcher(
        client=httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False),
        resolver=_public_resolver,
    )


def _fake_fetcher() -> FakeMediaFetcher:
    return FakeMediaFetcher().register(_FETCH_URL, _FETCH_BYTES)


@pytest.mark.parametrize("build", [_fake_fetcher, _http_fetcher], ids=["fake", "http"])
class TestMediaFetchContract:
    def test_the_content_is_returned_positioned_at_the_start(self, build: Any) -> None:
        """It is handed straight to ``StorageProvider.put``, which reads it once."""
        call = build().fetch(FetchRequest(url=_FETCH_URL))
        assert call.result.content.read() == _FETCH_BYTES

    def test_the_checksum_is_of_the_bytes_that_arrived(self, build: Any) -> None:
        """Deduplication happens on this digest before anything is stored."""
        call = build().fetch(FetchRequest(url=_FETCH_URL))
        assert call.result.checksum_sha256 == hashlib.sha256(_FETCH_BYTES).hexdigest()
        assert call.result.size_bytes == len(_FETCH_BYTES)

    def test_the_media_type_is_reported(self, build: Any) -> None:
        call = build().fetch(FetchRequest(url=_FETCH_URL))
        assert call.result.content_type == "video/mp4"

    def test_a_media_type_outside_the_allowlist_is_refused(self, build: Any) -> None:
        with pytest.raises(ProviderError):
            build().fetch(FetchRequest(url=_FETCH_URL, accepted_media_types=("audio/",)))

    def test_the_byte_ceiling_is_enforced(self, build: Any) -> None:
        with pytest.raises(ProviderError):
            build().fetch(FetchRequest(url=_FETCH_URL, max_bytes=4))

    def test_usage_counts_the_bytes_even_though_it_costs_nothing(self, build: Any) -> None:
        """Zero today because egress here is not billed; the count is what M7
        reconciles a hosted bucket's invoice against."""
        call = build().fetch(FetchRequest(url=_FETCH_URL))
        assert call.usage.cost.is_zero
        assert call.usage.units["bytes"] == len(_FETCH_BYTES)


# =============================================================================
# VideoRenderer
#
# One implementation today. The real FFmpeg adapter joins this parameter list
# when it lands, and has to satisfy the same assertions: the file that comes
# back is measured rather than described, and a plan that burns captions with
# no cues is refused rather than rendered blank.
# =============================================================================

_RENDER_PLAN = RenderPlan(
    cuts=(
        Cut(
            source_storage_key="assets/1/source",
            start_s=Decimal("10.000"),
            end_s=Decimal("40.000"),
        ),
    ),
    content_type=ContentType.CREATIVE_CLIP,
    width=1080,
    height=1920,
    fps=None,
    ops=(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        Reframe(width=1080, height=1920, fit=FitMode.CROP, background="#000000"),
    ),
    template_name="vertical",
    template_version=1,
    renderer_version="ffmpeg-1.0",
)


def _fake_renderer() -> FakeVideoRenderer:
    return FakeVideoRenderer(storage=InMemoryStorage())


@pytest.mark.parametrize("build", [_fake_renderer], ids=["fake"])
class TestVideoRendererContract:
    def test_the_clip_is_stored_where_it_was_asked_for(self, build: Any) -> None:
        renderer = build()
        call = renderer.render(RenderRequest(plan=_RENDER_PLAN, output_key="clips/1/clip.mp4"))
        assert call.result.storage_key == "clips/1/clip.mp4"

    def test_what_comes_back_is_a_measurement_not_the_plan_repeated(self, build: Any) -> None:
        """QC compares the probe with the plan, so a renderer that echoed the
        plan back as its probe would make QC unable to detect anything."""
        call = build().render(RenderRequest(plan=_RENDER_PLAN, output_key="clips/1/clip.mp4"))
        probe = call.result.probe
        assert probe.size_bytes > 0
        assert call.result.checksum_sha256

    def test_the_same_plan_renders_to_the_same_bytes(self, build: Any) -> None:
        """Which is what makes a re-render detectable as a re-render."""
        first = build().render(RenderRequest(plan=_RENDER_PLAN, output_key="clips/1/clip.mp4"))
        second = build().render(RenderRequest(plan=_RENDER_PLAN, output_key="clips/1/clip.mp4"))
        assert first.result.checksum_sha256 == second.result.checksum_sha256

    def test_burning_captions_without_cues_is_refused(self, build: Any) -> None:
        """A caption track that silently came out empty is indistinguishable
        from a template that never wanted one."""
        plan = replace(
            _RENDER_PLAN,
            ops=(
                *_RENDER_PLAN.ops,
                BurnCaptions(
                    position=Position.BOTTOM,
                    font_size_ratio=Decimal("0.045"),
                    max_chars_per_line=42,
                    max_lines=2,
                    box_colour="#000000",
                    text_colour="#FFFFFF",
                ),
            ),
        )
        with pytest.raises(ProviderError):
            build().render(RenderRequest(plan=plan, output_key="clips/1/clip.mp4"))

    def test_rendering_is_accounted_for_even_when_it_is_free(self, build: Any) -> None:
        """Local compute costs nothing and is still counted: the seconds are
        what a hosted renderer would bill, and what M7 reconciles against."""
        call = build().render(RenderRequest(plan=_RENDER_PLAN, output_key="clips/1/clip.mp4"))
        assert call.usage.category is CostCategory.COMPUTE
        assert call.usage.units["clip_seconds"] > 0

    def test_probing_something_that_was_never_stored_raises(self, build: Any) -> None:
        with pytest.raises(ProviderError):
            build().probe("clips/nothing/here.mp4")


# =============================================================================
# Voice / Avatar - the expensive ports
# =============================================================================


class TestMediaGenerationContract:
    def test_voice_cost_scales_with_characters(self) -> None:
        """Budget enforcement at M4 depends on real units, not a flat price."""
        client = FakeVoiceClient(cost_per_1k_chars="1.00")
        short = client.synthesize(VoiceRequest(text="a" * 100, voice_id="v"))
        long = client.synthesize(VoiceRequest(text="a" * 1000, voice_id="v"))
        assert long.usage.cost.amount > short.usage.cost.amount
        assert long.usage.units["characters"] == 1000

    def test_empty_voice_text_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            VoiceRequest(text="   ", voice_id="v")

    def test_avatar_returns_requested_dimensions(self) -> None:
        call = FakeAvatarClient().render(
            AvatarRequest(audio_storage_key="a.mp3", avatar_id="x", width=1080, height=1920)
        )
        assert (call.result.width, call.result.height) == (1080, 1920)

    def test_zero_dimensions_are_rejected(self) -> None:
        with pytest.raises(ValueError):
            AvatarRequest(audio_storage_key="a.mp3", avatar_id="x", width=0, height=1920)


# =============================================================================
# Publisher - the capability ladder (SPEC 26, SPEC 6.1)
# =============================================================================


def _request(**overrides: Any) -> PublishRequest:
    clip, account = uuid.uuid4(), uuid.uuid4()
    defaults: dict[str, Any] = {
        "clip_id": clip,
        "account_id": account,
        "platform": "fake-platform",
        "media_key": "clips/a.mp4",
        "caption": "hello",
        "idempotency_key": publish_key(clip, account, "fake-platform"),
    }
    return PublishRequest(**{**defaults, **overrides})


class TestPublisherContract:
    def test_idempotency_key_is_mandatory(self) -> None:
        """A publish request without one cannot be made safe afterwards."""
        with pytest.raises(ValueError, match="idempotency_key"):
            PublishRequest(
                clip_id=uuid.uuid4(),
                account_id=uuid.uuid4(),
                platform="p",
                media_key="k",
                caption="c",
            )

    def test_official_publisher_publishes(self) -> None:
        publisher = FakeOfficialPublisher()
        assert publisher.capability() is PublishMode.OFFICIAL_API
        call = publisher.publish(_request())
        assert call.result.published
        assert call.result.external_post_id

    def test_replayed_request_does_not_publish_twice(self) -> None:
        """SPEC 15: the same key returns the first outcome, creating nothing new."""
        publisher = FakeOfficialPublisher()
        request = _request()
        first = publisher.publish(request)
        second = publisher.publish(request)
        assert first.result.external_post_id == second.result.external_post_id
        assert len(publisher.published) == 1

    def test_assisted_publisher_refuses_to_automate(self) -> None:
        publisher = FakeAssistedPublisher()
        assert publisher.capability() is PublishMode.ASSISTED
        with pytest.raises(UnsupportedCapabilityError):
            publisher.publish(_request())

    def test_assisted_package_is_actionable(self) -> None:
        """ASSISTED is a success case; a vague package pushes risk onto the operator."""
        package = FakeAssistedPublisher().prepare_assisted(
            _request(caption="watch this", hashtags=("#a", "#b"))
        )
        assert package.media_url
        assert package.caption == "watch this"
        assert package.hashtags == ("#a", "#b")
        assert len(package.instructions) >= 3

    def test_unsupported_publisher_refuses_everything(self) -> None:
        """SPEC 6.1: there is no rung below UNSUPPORTED. The system stops."""
        publisher = FakeUnsupportedPublisher()
        assert publisher.capability() is PublishMode.UNSUPPORTED
        with pytest.raises(UnsupportedCapabilityError):
            publisher.publish(_request())
        with pytest.raises(UnsupportedCapabilityError):
            publisher.prepare_assisted(_request())

    @pytest.mark.parametrize(
        ("mode", "expected"),
        [
            (PublishMode.OFFICIAL_API, True),
            (PublishMode.AUTHORIZED_INTEGRATION, True),
            (PublishMode.ASSISTED, False),
            (PublishMode.UNSUPPORTED, False),
        ],
    )
    def test_capability_ladder_ordering(self, mode: PublishMode, expected: bool) -> None:
        assert mode.is_automatic is expected


# =============================================================================
# MetricsProvider
# =============================================================================


class TestMetricsContract:
    def test_snapshot_carries_evidence_source(self) -> None:
        """V7 #6: a number typed by a human must be labelled as such."""
        provider = FakeMetricsProvider()
        call = provider.fetch(uuid.uuid4(), "ext-1")
        assert call.result.evidence_source is not None

    def test_unreported_counter_is_none_not_zero(self) -> None:
        """Zero is a measurement; None is the absence of one."""
        call = FakeMetricsProvider().fetch(uuid.uuid4(), "ext-1")
        assert call.result.saves is None
        assert call.result.views is not None

    def test_manual_platform_refuses_automatic_collection(self) -> None:
        provider = FakeMetricsProvider(automatic=False)
        assert not provider.supports_automatic_collection()
        with pytest.raises(UnsupportedCapabilityError):
            provider.fetch(uuid.uuid4(), "ext-1")

    def test_negative_counters_are_rejected(self) -> None:
        from datetime import UTC, datetime

        from cros.core.domain.enums import EvidenceSource
        from cros.core.ports.measurement import MetricSnapshot

        with pytest.raises(ValueError):
            MetricSnapshot(
                post_id=uuid.uuid4(),
                observed_at=datetime.now(UTC),
                evidence_source=EvidenceSource.OFFICIAL_API,
                views=-1,
            )


# =============================================================================
# The shipped measurement adapters
#
# Both are manual, and both exist to make that fact loud. The contract they
# have to satisfy is the one an automatic collector will also have to: declare
# the capability honestly, and *raise* where it cannot deliver rather than
# returning an empty snapshot that reads like a post nobody watched.
# =============================================================================


class TestRealMeasurementProviders:
    def test_metrics_declare_themselves_manual(self) -> None:
        provider = ManualMetricsProvider("tiktok")

        assert isinstance(provider, MetricsProvider)
        assert not provider.supports_automatic_collection()

    def test_fetching_metrics_raises_rather_than_returning_nothing(self) -> None:
        """An empty snapshot is indistinguishable from a post nobody watched,
        and the difference is the whole of M7."""
        with pytest.raises(UnsupportedCapabilityError) as caught:
            ManualMetricsProvider("tiktok").fetch(uuid.uuid4(), "ext-1")

        assert "cli.measure" in str(caught.value.context.get("remediation", ""))

    def test_payouts_declare_themselves_manual(self) -> None:
        provider = ManualPayoutProvider("whop")

        assert isinstance(provider, PayoutProvider)
        assert not provider.supports_automatic_collection()

    def test_fetching_payouts_raises_rather_than_returning_an_empty_statement(self) -> None:
        """An empty list would read as "no money came", which is a claim."""
        with pytest.raises(UnsupportedCapabilityError):
            ManualPayoutProvider("whop").fetch_payouts()


# =============================================================================
# NotificationProvider
#
# The case this module's docstring anticipates: a real adapter joins the
# parameter list and must pass the assertions the fake always has. Telegram is
# driven through an httpx MockTransport, so nothing here reaches the network -
# the transport has nowhere to go.
# =============================================================================


class _RecordingTransport(httpx.MockTransport):
    """Answers like the Bot API and keeps what it was asked."""

    def __init__(self, *, fail_with: Exception | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._next_message_id = itertools.count(500)
        self._fail_with = fail_with
        super().__init__(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if self._fail_with is not None:
            raise self._fail_with
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content or b"{}")
        self.calls.append((method, payload))
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "message_id": next(self._next_message_id),
                    "chat": {"id": payload.get("chat_id", 0)},
                },
            },
        )


def _telegram_provider(*, fail_with: Exception | None = None) -> Any:
    transport = _RecordingTransport(fail_with=fail_with)
    api = BotApi("123456:test-token", client=httpx.Client(transport=transport))
    provider = TelegramNotificationProvider(api, chat_id=42)
    # Hung on the provider so a test can inspect what was sent without every
    # builder having to return a tuple its callers unpack.
    provider.transport = transport  # type: ignore[attr-defined]
    return provider


def _fake_notifier(*, fail_with: Exception | None = None) -> Any:
    return FakeNotificationProvider(chat_id=42, fail_with=fail_with)


NOTIFIER_BUILDERS = [
    pytest.param(_fake_notifier, id="fake"),
    pytest.param(_telegram_provider, id="telegram"),
]

#: How each transport fails. The fake raises the exception it was given; the
#: real one has to be broken at the socket, because a provider that could be
#: told to fail is not being tested for what happens when it does.
NOTIFIER_FAILURES = {
    _fake_notifier: ProviderUnavailableError("transport is down"),
    _telegram_provider: httpx.ConnectError("connection refused"),
}


@pytest.mark.parametrize("build", NOTIFIER_BUILDERS)
class TestNotificationContract:
    def test_send_reports_where_the_message_landed(self, build: Any) -> None:
        """The coordinates are not decoration: they are how a card's buttons
        get stripped once one of them has been pressed."""
        delivered = build().send(OutboundMessage(text="hello"))
        assert delivered.chat_id == 42
        assert delivered.message_id > 0

    def test_edit_keeps_the_message_in_place(self, build: Any) -> None:
        provider = build()
        delivered = provider.send(OutboundMessage(text="before"))
        again = provider.edit(delivered, OutboundMessage(text="after"))
        assert (again.chat_id, again.message_id) == (delivered.chat_id, delivered.message_id)

    def test_a_message_can_carry_buttons(self, build: Any) -> None:
        provider = build()
        button = ActionButton(action_id=uuid.uuid4(), label="Approve")
        delivered = provider.send(OutboundMessage(text="decide", buttons=(button,)))
        assert delivered.message_id > 0

    def test_a_failed_delivery_raises_rather_than_returning_nothing(self, build: Any) -> None:
        """SPEC 4: an undelivered approval request is not an approval.

        A provider that returned a falsy value here would let a caller read
        "the operator never saw it" as "the operator did not approve it",
        which is true, and then as "so carry on", which is not.
        """
        provider = build(fail_with=NOTIFIER_FAILURES[build])
        with pytest.raises(ProviderUnavailableError):
            provider.send(OutboundMessage(text="anything"))


class TestTelegramCallbackData:
    """The rule the whole control plane rests on (SPEC 4, SPEC 15)."""

    def test_callback_data_is_the_action_id_and_nothing_else(self) -> None:
        """Callback data is unsigned, replayable and 64 bytes.

        Anything meaningful in it is forgeable by whoever holds the chat and
        truncated by the limit. So the payload is one opaque id pointing at a
        row that holds the entity, the action and the state it was rendered
        against - and this test is what stops a convenience field being added
        to it later.
        """
        provider = _telegram_provider()
        action_id = uuid.uuid4()
        provider.send(
            OutboundMessage(
                text="Approve this campaign?",
                buttons=(ActionButton(action_id=action_id, label="Approve"),),
            )
        )

        _, payload = provider.transport.calls[-1]
        data = payload["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        assert data == str(action_id)
        assert len(data.encode()) <= 64

    def test_each_button_gets_its_own_row(self) -> None:
        """Approve and Reject must not end up under the same thumb."""
        provider = _telegram_provider()
        provider.send(
            OutboundMessage(
                text="decide",
                buttons=(
                    ActionButton(action_id=uuid.uuid4(), label="Approve"),
                    ActionButton(action_id=uuid.uuid4(), label="Reject"),
                ),
            )
        )
        keyboard = provider.transport.calls[-1][1]["reply_markup"]["inline_keyboard"]
        assert [len(row) for row in keyboard] == [1, 1]

    def test_a_question_aims_the_keyboard_at_itself(self) -> None:
        """``force_reply`` is the whole routing mechanism for a typed answer.

        With it, Telegram puts ``reply_to_message`` on what the operator sends
        and the control plane finds the pending question by that message id.
        Without it the answer arrives as a bare line of text tied to nothing,
        and the only way back would be a conversation state kept somewhere -
        which is the thing there is no good way to get right.
        """
        provider = _telegram_provider()
        provider.send(
            OutboundMessage(
                text="Reply with the URL.",
                force_reply=True,
                input_placeholder="https://…",
            )
        )

        markup = provider.transport.calls[-1][1]["reply_markup"]
        assert markup["force_reply"] is True
        assert markup["input_field_placeholder"] == "https://…"

    def test_an_over_long_placeholder_is_cut_rather_than_refused(self) -> None:
        """64 is the documented ceiling, and it is honoured whether or not it bites.

        Probing the live API shows a longer one is not currently refused. That is
        a tolerance, not a promise, and the day it tightens the failure would be
        a 400 on the *question* - leaving a card already stripped of its buttons
        and nothing on screen to answer.
        """
        provider = _telegram_provider()
        provider.send(OutboundMessage(text="?", force_reply=True, input_placeholder="x" * 200))

        markup = provider.transport.calls[-1][1]["reply_markup"]
        assert len(markup["input_field_placeholder"]) == 64

    def test_a_message_cannot_both_offer_buttons_and_ask_a_question(self) -> None:
        """One message carries one ``reply_markup``.

        A message asking for both would silently lose one of them, and which
        half survived would decide whether the operator could answer at all. So
        the port refuses the combination rather than letting the transport pick.
        """
        with pytest.raises(ValueError):
            OutboundMessage(
                text="decide",
                buttons=(ActionButton(action_id=uuid.uuid4(), label="Approve"),),
                force_reply=True,
            )

    def test_over_long_text_is_truncated_rather_than_refused(self) -> None:
        """Telegram rejects a message over 4096 characters.

        An operator losing a card to a 400 they never see is worse than an
        operator reading a card that says it was cut short.
        """
        provider = _telegram_provider()
        provider.send(OutboundMessage(text="x" * 5000))
        text = provider.transport.calls[-1][1]["text"]
        assert len(text) <= 4096
        assert text.endswith("truncated]")

    def test_a_refusal_is_not_reported_as_unavailability(self) -> None:
        """400 and 429 mean different things to a caller.

        One says "this request was wrong", the other says "try later". A
        control plane that retried the first would repeat a refusal for ever.
        """

        def refuse(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, json={"ok": False, "description": "chat not found"})

        api = BotApi("123:t", client=httpx.Client(transport=httpx.MockTransport(refuse)))
        with pytest.raises(ProviderError) as caught:
            TelegramNotificationProvider(api, chat_id=42).send(OutboundMessage(text="hi"))
        assert not isinstance(caught.value, ProviderUnavailableError)

    def test_rate_limiting_is_reported_as_unavailability(self) -> None:
        def throttle(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429,
                json={
                    "ok": False,
                    "description": "Too Many Requests",
                    "parameters": {"retry_after": 7},
                },
            )

        api = BotApi("123:t", client=httpx.Client(transport=httpx.MockTransport(throttle)))
        with pytest.raises(ProviderUnavailableError) as caught:
            TelegramNotificationProvider(api, chat_id=42).send(OutboundMessage(text="hi"))
        assert caught.value.context["retry_after"] == 7

    def test_the_bot_token_never_reaches_an_exception(self) -> None:
        """The token lives in the request URL, and httpx puts the URL in its
        error messages. Every one of those is caught and replaced, because an
        exception string is a log line and a log line leaves the building."""
        token = "123456:AAHveryverysecretvalue00000000000000"

        def explode(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        api = BotApi(token, client=httpx.Client(transport=httpx.MockTransport(explode)))
        with pytest.raises(ProviderUnavailableError) as caught:
            api.call("getMe")

        rendered = str(caught.value) + repr(caught.value.context)
        assert token not in rendered
        assert "AAHvery" not in rendered


# =============================================================================
# Publisher
#
# One implementation today, and it is the honest one: assisted mode needs no
# platform API, which is why it exists while the adapters wait on developer
# access. When a real adapter lands it joins this parameter list and has to
# satisfy the same assertions - above all that ``capability()`` reports what is
# verified rather than what is hoped for, and that anything it cannot do
# automatically raises rather than returning a result that says so quietly.
# =============================================================================


def _assisted_publisher() -> AssistedPublisher:
    storage = InMemoryStorage()
    storage.put("clips/1/clip.mp4", io.BytesIO(b"clip"), content_type="video/mp4")
    return AssistedPublisher("tiktok", storage=storage)


_PUBLISH_REQUEST = PublishRequest(
    clip_id=uuid.UUID("0f000000-0000-4000-8000-000000000001"),
    account_id=uuid.UUID("0a000000-0000-4000-8000-000000000002"),
    platform="tiktok",
    media_key="clips/1/clip.mp4",
    caption="a clip",
    hashtags=("#ad",),
    idempotency_key="contract-key",
)


@pytest.mark.parametrize("build", [_assisted_publisher], ids=["assisted"])
class TestRealPublisherContract:
    """The shipped adapters, against the port the fakes above define.

    Separate from ``TestPublisherContract`` because that one pins the
    *contract* using fakes that can reach every rung of the ladder; this
    one pins the implementations that actually exist, of which there is
    one. A real API adapter joins this parameter list when access lands.
    """

    def test_it_declares_a_capability_from_the_ladder(self, build: Any) -> None:
        assert build().capability() in set(PublishMode)

    def test_a_manual_package_is_always_available(self, build: Any) -> None:
        """The port says "always", and it is the promise that keeps the system
        able to publish at all while no automatic path is authorised."""
        package = build().prepare_assisted(_PUBLISH_REQUEST)

        assert package.media_url
        assert package.instructions

    def test_a_publisher_that_cannot_publish_automatically_raises(self, build: Any) -> None:
        """Never a ``PublishResult`` carrying ``published=False``. That is the
        shape a caller forgets to check, and the cost of forgetting is a clip
        recorded as published that nobody uploaded."""
        publisher = build()
        if publisher.capability() in (PublishMode.OFFICIAL_API, PublishMode.AUTHORIZED_INTEGRATION):
            pytest.skip("this publisher has an automatic path")

        with pytest.raises(UnsupportedCapabilityError):
            publisher.publish(_PUBLISH_REQUEST)

    def test_it_satisfies_the_protocol(self, build: Any) -> None:
        assert isinstance(build(), Publisher)
