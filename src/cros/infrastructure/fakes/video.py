"""In-memory VideoRenderer fake.

It does not encode anything. What it does is the part the pipeline depends on:
it writes a deterministic object to storage, measures *that object*, and reports
a probe that agrees with the plan it was given - so a clip rendered by the fake
passes QC for the same reason a real one would, rather than because QC was
skipped.

The knobs exist to make it disagree. ``duration_drift``, ``frame_override`` and
``drop_audio`` each produce exactly one of the failures QC is built to catch,
which is how the QC path is exercised end to end without a broken encoder.

What is deliberately *not* reimplemented here is the filtergraph: burning a
caption, compositing a watermark and normalising loudness are the real adapter's
job and are tested against it. The fake records that it was asked, so a step
that forgets to pass the cues still fails a test.
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import replace
from decimal import Decimal

from cros.core.domain.enums import CostCategory
from cros.core.errors import ProviderError
from cros.core.ports.storage import StorageProvider
from cros.core.ports.usage import Money, ProviderCall, Usage
from cros.core.ports.video import RenderedClip, RenderRequest
from cros.core.render.models import MediaProbe

#: Roughly a megabyte per second of clip, which is the order of magnitude an
#: H.264 social video actually lands on. It matters only because QC checks that
#: the file is big enough to plausibly hold the clip.
BYTES_PER_SECOND = 1_000_000


class FakeVideoRenderer:
    """Writes a plausible object and reports a probe that matches the plan."""

    def __init__(
        self,
        *,
        storage: StorageProvider,
        duration_drift: Decimal = Decimal("0"),
        frame_override: tuple[int, int] | None = None,
        drop_audio: bool = False,
        bytes_per_second: int = BYTES_PER_SECOND,
        fail_with: Exception | None = None,
    ) -> None:
        self._storage = storage
        self._duration_drift = duration_drift
        self._frame_override = frame_override
        self._drop_audio = drop_audio
        self._bytes_per_second = bytes_per_second
        self._fail_with = fail_with
        self._probes: dict[str, MediaProbe] = {}
        self.requests: list[RenderRequest] = []

    def register_probe(self, storage_key: str, probe: MediaProbe) -> FakeVideoRenderer:
        """Declare what a stored file measures as.

        Sources have to be declared rather than guessed. A fake that inferred a
        source's duration from its byte count would answer "0.012 seconds" for
        a test fixture holding twelve kilobytes, and every plan against it would
        be refused for a span outside the file - which is a fact about the fake,
        not about anything under test.
        """
        self._probes[storage_key] = probe
        return self

    @property
    def renderer_id(self) -> str:
        return "fake-renderer"

    def render(self, request: RenderRequest) -> ProviderCall[RenderedClip]:
        self.requests.append(request)
        if self._fail_with is not None:
            raise self._fail_with

        plan = request.plan
        if plan.has("burn_captions") and not request.captions:
            # The real renderer refuses for the same reason: a caption track
            # that silently came out empty looks exactly like a template that
            # never wanted one.
            raise ProviderError(
                "The plan burns captions and no cues were supplied",
                renderer=self.renderer_id,
                output_key=request.output_key,
            )

        duration = plan.duration_s + self._duration_drift
        payload = self._bytes(request, duration)
        stored = self._storage.put(
            request.output_key,
            io.BytesIO(payload),
            content_type="video/mp4",
            metadata=request.metadata,
        )
        width, height = self._frame_override or (plan.width, plan.height)
        probe = MediaProbe(
            duration_s=duration,
            width=width,
            height=height,
            size_bytes=len(payload),
            # Audio passes through unless something drops it. Whether the plan
            # *normalises* the audio is a different question from whether the
            # clip has any, and conflating the two is precisely the filter-chain
            # bug QC exists to catch.
            has_audio=not self._drop_audio,
            video_codec="h264",
            audio_codec="aac",
            fps=None if plan.fps is None else Decimal(plan.fps),
        )
        # A renderer measures the file it wrote, so probing the clip afterwards
        # - which is what QC does - has to agree with what render() reported.
        self.register_probe(stored.key, probe)
        return ProviderCall(
            result=RenderedClip(
                storage_key=stored.key,
                checksum_sha256=hashlib.sha256(payload).hexdigest(),
                probe=probe,
            ),
            usage=Usage(
                provider=self.renderer_id,
                category=CostCategory.COMPUTE,
                cost=Money.zero(),
                units={"clip_seconds": duration},
            ),
        )

    def probe(self, storage_key: str) -> ProviderCall[MediaProbe]:
        if not self._storage.exists(storage_key):
            raise ProviderError("FakeVideoRenderer has nothing stored here", key=storage_key)
        stored = self._storage.stat(storage_key)
        registered = self._probes.get(storage_key)
        probe = (
            replace(registered, size_bytes=stored.size_bytes)
            if registered is not None
            else MediaProbe(
                duration_s=Decimal(stored.size_bytes) / Decimal(self._bytes_per_second),
                width=1920,
                height=1080,
                size_bytes=stored.size_bytes,
                has_audio=True,
                video_codec="h264",
                audio_codec="aac",
            )
        )
        return ProviderCall(
            result=probe,
            usage=Usage(
                provider=self.renderer_id,
                category=CostCategory.COMPUTE,
                cost=Money.zero(),
            ),
        )

    def _bytes(self, request: RenderRequest, duration: Decimal) -> bytes:
        """Deterministic content: the same plan always produces the same file.

        Derived from the plan's payload rather than random, so a test that
        renders twice can assert the checksums match - which is what makes a
        re-render detectable as a re-render.
        """
        seed = hashlib.sha256(repr(request.plan.payload()).encode()).digest()
        size = max(1, int(duration * self._bytes_per_second))
        return (seed * (size // len(seed) + 1))[:size]
