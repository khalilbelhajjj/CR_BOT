"""Video rendering port (SPEC 24).

The interface between "what this clip should be" and "some program that can cut
video". FFmpeg is the implementation CROS ships, and the domain knows nothing
about it: a plan is a value, a rendered clip is a value, and what happens in
between is a provider like any other.

**A renderer executes the plan or refuses it.** There is no partial success. A
renderer that silently skipped an operation it did not understand would produce
a file that passes QC on duration and frame size and is missing the watermark
the brief required - and QC cannot detect a missing watermark, because it does
not watch the video.

**Probing is the other half of the port**, and it is deliberately here rather
than in a separate one: whatever can cut a video can measure it, and QC needs a
measurement of the file that was actually written, not of the file the renderer
believes it wrote.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from cros.core.ports.usage import ProviderCall
from cros.core.render.models import CaptionCue, MediaProbe, RenderPlan


@dataclass(frozen=True, slots=True)
class RenderRequest:
    """One clip to produce, and where to put it.

    ``captions`` is empty unless the plan carries a ``burn_captions`` operation.
    A renderer given cues it was not asked to burn ignores them; a renderer
    asked to burn captions and given none refuses, because a caption track that
    silently came out empty is indistinguishable from a template that never
    wanted one.
    """

    plan: RenderPlan
    output_key: str
    captions: tuple[CaptionCue, ...] = ()
    #: Passed through to the stored object, so a clip in the bucket can be
    #: traced to the campaign and the clip row without a database.
    metadata: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RenderedClip:
    """A file that now exists, described by measurement rather than intention."""

    storage_key: str
    checksum_sha256: str
    probe: MediaProbe

    @property
    def size_bytes(self) -> int:
        return self.probe.size_bytes


@runtime_checkable
class VideoRenderer(Protocol):
    @property
    def renderer_id(self) -> str: ...

    def render(self, request: RenderRequest) -> ProviderCall[RenderedClip]:
        """Execute a plan and store the result, or raise.

        Raises:
            ProviderUnavailableError: the renderer itself is not usable - the
                binary is missing, the codec is unsupported. Nothing about the
                clip, so the clip is not failed for it.
            ProviderError: this plan could not be rendered from this source.
        """
        ...

    def probe(self, storage_key: str) -> ProviderCall[MediaProbe]:
        """Measure a stored file. Used on sources before planning and on clips
        after rendering."""
        ...
