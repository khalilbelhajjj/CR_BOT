"""The FFmpeg renderer (SPEC 24).

Executes a :class:`~cros.core.render.models.RenderPlan` by building a filter
chain and running ``ffmpeg`` once, then measures the file it wrote with
``ffprobe``. Everything decided is decided in the plan; this module only
translates it, which is what keeps "what the clip is" reviewable without reading
a filtergraph.

Five things here are load-bearing:

**The argument vector is a list and there is no shell.** Caption text comes from
a transcript and overlay text comes from a template, and both are strings a
human typed or a model produced. A filtergraph is a small language with its own
metacharacters, so text is escaped for *that* language before it goes in, and
never for a shell, because no shell is involved.

**A missing binary is not a failed clip.** ``ffmpeg`` absent, ``ffprobe`` absent
and a build without libx264 all raise ``ProviderUnavailableError``, which the
pipeline re-raises rather than treating as a broken source - the same rule the
transcription adapter follows.

**Every operation in the plan is executed or the plan is refused.** A renderer
that quietly skipped an operation it did not recognise would produce a file that
passes QC on duration and frame size while missing the watermark the brief
demanded, and QC cannot see a missing watermark.

**Renders are bit-exact.** ``-fflags +bitexact`` and friends keep the encoder
from writing an encoding date into the container, so the same plan over the same
source produces the same bytes - which is what makes a re-render detectable as a
re-render rather than as a different clip.

**The clip is measured, not described.** What comes back is ``ffprobe``'s
reading of the file on disk. A renderer that reported the plan back as its own
output would leave QC comparing a number with itself.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from itertools import pairwise
from pathlib import Path
from typing import Any, Final

from cros.core.domain.enums import CostCategory
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.logging import get_logger
from cros.core.policies.render_loader import RenderPolicy
from cros.core.ports.storage import StorageProvider
from cros.core.ports.usage import Money, ProviderCall, Usage
from cros.core.ports.video import RenderedClip, RenderRequest
from cros.core.render.layout import TileBand
from cros.core.render.models import (
    Assemble,
    BurnCaptions,
    BurnHookCard,
    CaptionCue,
    CaptionStyle,
    CueWord,
    DrawText,
    FitMode,
    FramePoint,
    MediaProbe,
    NormaliseAudio,
    Overlay,
    Position,
    Reframe,
    RenderPlan,
    Trim,
    ZoomPoint,
)

logger = get_logger(__name__)

RENDERER_ID: Final[str] = "ffmpeg"

#: Encoder names, by the codec the policy states. The policy speaks in codecs;
#: FFmpeg wants an encoder, and they are not the same word.
_VIDEO_ENCODERS: Final[dict[str, str]] = {"h264": "libx264", "hevc": "libx265"}
_AUDIO_ENCODERS: Final[dict[str, str]] = {"aac": "aac", "opus": "libopus"}


def _text_y(position: Position, policy: RenderPolicy) -> str:
    """Where burned text sits, as a y expression FFmpeg understands.

    **Inside the phone's safe area, not the frame's.** The margin used to be a
    twentieth of the frame, and on a vertical short that is underneath the
    caption stack on TikTok, the handle on Reels and the title on Shorts - so a
    discount code the brief *requires* was burned into the file and covered on
    every platform it was posted to. QC cannot catch that: the pixels are
    there, correct, and unread.

    The bands come from the render policy, set at the worst case of the three
    platforms rather than an average, because one clip is posted to all of them.
    """
    if position is Position.TOP:
        return f"h*{policy.output.safe_top_ratio}"
    if position is Position.CENTER:
        return "(h-text_h)/2"
    return f"h-text_h-h*{policy.output.safe_bottom_ratio}"


def _caption_margin(position: Position, height: int, policy: RenderPolicy) -> int:
    """How far a burned caption sits from the edge it is aligned to.

    The same safe bands ``_text_y`` uses, and for the same reason: a caption
    inside them is in the file and under the platform's own interface. libass
    measures ``MarginV`` from whichever edge the alignment names, so one value
    serves top and bottom; ``CENTER`` is aligned to neither and the margin is
    ignored, which is why it gets the frame-relative fallback rather than a
    band it has no edge for.
    """
    if position is Position.TOP:
        return max(1, int(height * policy.output.safe_top_ratio))
    if position is Position.BOTTOM:
        return max(1, int(height * policy.output.safe_bottom_ratio))
    return max(1, height // 16)


#: The same three places for an image overlay.
_OVERLAY_XY: Final[dict[Position, tuple[str, str]]] = {
    Position.TOP: ("(W-w)/2", "H/20"),
    Position.CENTER: ("(W-w)/2", "(H-h)/2"),
    Position.BOTTOM: ("(W-w)/2", "H-h-H/20"),
}

#: libass alignment codes: 8 is top-centre, 5 middle-centre, 2 bottom-centre.
_ASS_ALIGNMENT: Final[dict[Position, int]] = {
    Position.TOP: 8,
    Position.CENTER: 5,
    Position.BOTTOM: 2,
}

_COPY_CHUNK_BYTES: Final[int] = 1024 * 1024

#: Filenames inside the per-render workspace. FFmpeg runs with that directory as
#: its working directory so these can be named without a path.
CAPTIONS_FILE: Final[str] = "captions.ass"
#: The opening card is a second subtitle file rather than a second style in the
#: first, because the two are independently present: footage that carries its own
#: burned subtitles has the captions dropped from the plan and still gets a hook.
HOOK_FILE: Final[str] = "hook.ass"
FONT_FILE: Final[str] = "font.ttf"

#: **No path ever enters a filtergraph.**
#:
#: A filter argument is unescaped more than once on its way to the filter, and
#: the escaping needed differs by level. On Windows a path carries both of the
#: characters that matter - the drive's colon separates options and the
#: separators are backslashes - and the first real render produced
#: ``UsersMSIAppDataLocal...`` from a perfectly ordinary temp path, because the
#: backslashes were consumed as escapes and the colon split the option.
#:
#: The fix is not more escaping. Everything a filter needs by name is written
#: into the workspace and named without a path, which leaves nothing to escape.
_NO_PATHS_IN_THE_GRAPH = True

#: A run that has not finished by now is not going to. Thirty seconds of video
#: takes seconds; this is the bound on a hung encoder, not a performance target.
DEFAULT_TIMEOUT_S: Final[int] = 900


class FfmpegRenderer:
    """A :class:`~cros.core.ports.video.VideoRenderer` backed by the binaries."""

    def __init__(
        self,
        *,
        storage: StorageProvider,
        policy: RenderPolicy,
        ffmpeg_path: str = "ffmpeg",
        ffprobe_path: str = "ffprobe",
        font_path: str | None = None,
        caption_font: str = "Arial",
        timeout_s: int = DEFAULT_TIMEOUT_S,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    ) -> None:
        self._storage = storage
        self._policy = policy
        self._ffmpeg = ffmpeg_path
        self._ffprobe = ffprobe_path
        #: FFmpeg's ``drawtext`` needs a font file on most builds. Left unset,
        #: a plan that burns fixed text is refused rather than rendered without
        #: it - which is the failure QC cannot see.
        self._font_path = font_path
        #: The family libass looks for. It falls back to whatever the system has
        #: when this one is absent, which is why the clip is reviewed by a human
        #: before it is published rather than after.
        self._caption_font = caption_font
        self._timeout_s = timeout_s
        self._runner = runner or _run

    @property
    def _crop_eval(self) -> str:
        """What this FFmpeg needs said to make a crop's ``x`` move per frame."""
        return _crop_eval_suffix(self._ffmpeg)

    @property
    def renderer_id(self) -> str:
        return RENDERER_ID

    # --- Port ---------------------------------------------------------------

    def render(self, request: RenderRequest) -> ProviderCall[RenderedClip]:
        plan = request.plan
        self._require_binary(self._ffmpeg, "ffmpeg")
        started = time.monotonic()

        with tempfile.TemporaryDirectory(prefix="cros-render-") as workspace:
            work = Path(workspace)
            # One download per *distinct* file, not per cut: an edit that takes
            # three pieces out of one video should not fetch it three times.
            staged = {
                key: self._stage(key, work / f"source{index}{_suffix(plan)}")
                for index, key in enumerate(plan.sources)
            }
            output = work / "clip.mp4"
            argv = self._build_argv(request, staged=staged, output=output, work=work)

            logger.info(
                "ffmpeg.render.start",
                output_key=request.output_key,
                duration_s=str(plan.duration_s),
                ops=[op.kind for op in plan.ops],
            )
            completed = self._runner(argv, self._timeout_s, str(work))
            if completed.returncode != 0:
                raise ProviderError(
                    "FFmpeg refused to render this plan",
                    renderer=RENDERER_ID,
                    output_key=request.output_key,
                    returncode=completed.returncode,
                    stderr=_tail(completed.stderr),
                )
            if not output.exists() or output.stat().st_size == 0:
                raise ProviderError(
                    "FFmpeg reported success and wrote nothing",
                    renderer=RENDERER_ID,
                    output_key=request.output_key,
                    stderr=_tail(completed.stderr),
                )

            probe = self._probe_file(output)
            payload = output.read_bytes()

        checksum = hashlib.sha256(payload).hexdigest()
        stored = self._storage.put(
            request.output_key,
            io.BytesIO(payload),
            content_type="video/mp4",
            metadata={**request.metadata, "checksum_sha256": checksum},
        )
        latency_ms = int((time.monotonic() - started) * 1000)
        logger.info(
            "ffmpeg.render.done",
            output_key=stored.key,
            size_bytes=probe.size_bytes,
            duration_s=str(probe.duration_s),
            latency_ms=latency_ms,
        )
        return ProviderCall(
            result=RenderedClip(storage_key=stored.key, checksum_sha256=checksum, probe=probe),
            usage=Usage(
                provider=RENDERER_ID,
                category=CostCategory.COMPUTE,
                # Zero, and meant literally: this is local CPU on hardware
                # already paid for. The seconds are what a hosted encoder bills.
                cost=Money.zero(),
                units={"clip_seconds": probe.duration_s},
                latency_ms=latency_ms,
            ),
        )

    def probe(self, storage_key: str) -> ProviderCall[MediaProbe]:
        self._require_binary(self._ffprobe, "ffprobe")
        started = time.monotonic()
        with tempfile.TemporaryDirectory(prefix="cros-probe-") as workspace:
            path = self._stage(storage_key, Path(workspace) / "media")
            probe = self._probe_file(path)
        return ProviderCall(
            result=probe,
            usage=Usage(
                provider=RENDERER_ID,
                category=CostCategory.COMPUTE,
                cost=Money.zero(),
                latency_ms=int((time.monotonic() - started) * 1000),
            ),
        )

    # --- Building the command ----------------------------------------------

    def _build_argv(
        self,
        request: RenderRequest,
        *,
        staged: dict[str, Path],
        output: Path,
        work: Path,
    ) -> list[str]:
        plan = request.plan
        encode = self._policy.encode

        argv: list[str] = [self._ffmpeg, "-hide_banner", "-nostdin", "-y"]
        # Bit-exact: no encoder string, no encoding date in the container. Two
        # renders of one plan are then the same file, byte for byte.
        argv += ["-fflags", "+bitexact", "-flags:v", "+bitexact", "-flags:a", "+bitexact"]

        if plan.assembled:
            argv += self._assembly_args(request, staged=staged, work=work)
        else:
            trim = _only_trim(plan)
            source = staged[plan.source_storage_key]
            # Before ``-i``: this is the fast seek, and it makes the output's
            # timestamps start at zero.
            argv += ["-ss", str(trim.start_s), "-t", str(plan.duration_s), "-i", str(source)]

            watermark = _first_overlay(plan)
            if watermark is not None:
                argv += ["-i", str(self._stage(watermark.storage_key, work / "watermark"))]

            video_chain = self._video_chain(request, work=work)
            fill = _blurred_fill(plan)
            if watermark is not None or fill is not None:
                argv += [
                    "-filter_complex",
                    self._single_source_graph(
                        fill, video_chain, watermark, _single_path(plan), _single_tiles(plan)
                    ),
                    "-map",
                    "[out]",
                ]
                argv += ["-map", "0:a?"]
            elif video_chain:
                argv += ["-vf", video_chain]

        # Only for a single cut: an assembly normalises inside its own graph,
        # because FFmpeg will not mix simple and complex filtering on one
        # stream. See ``_assembly_args``.
        audio = None if plan.assembled else _first_normalise(plan)
        if audio is not None:
            argv += ["-af", _loudnorm(audio.target_lufs, encode.audio_sample_rate_hz)]

        argv += [
            "-c:v",
            _encoder(encode.video_codec, _VIDEO_ENCODERS, "video"),
            "-crf",
            str(encode.crf),
            "-preset",
            encode.preset,
            "-pix_fmt",
            encode.pixel_format,
            "-c:a",
            _encoder(encode.audio_codec, _AUDIO_ENCODERS, "audio"),
            "-b:a",
            f"{encode.audio_bitrate_kbps}k",
            "-ar",
            str(encode.audio_sample_rate_hz),
            "-movflags",
            "+faststart",
        ]
        if plan.fps is not None:
            argv += ["-r", str(plan.fps)]
        argv.append(str(output))
        return argv

    def _assembly_args(
        self, request: RenderRequest, *, staged: dict[str, Path], work: Path
    ) -> list[str]:
        """Inputs and the filter graph that joins the cuts into one clip.

        **Every piece is brought to the output frame before it is joined**, not
        after. ``concat`` refuses streams whose size, pixel format or sample
        aspect differ, and the pieces of a real edit come from different files
        shot differently - so the reframe the plan lists once is applied to each
        piece here. Same result, and the only order that works.

        **One input per cut, and the span taken on the input.** Four cuts out of
        one file are four ``-i`` of the same staged path, not one input read
        four times - because two ``trim`` filters fed from a single input do
        **not** both hold their end. Measured on FFmpeg 5.1 (the container's;
        the host's 9.0 is fine, which is why the suite never saw it): a graph
        trimming ``161.580-168.080`` and ``123.580-137.580`` out of one input
        rendered the second piece as **44.500s** - its own start, the *other*
        branch's end - and a five-cut edit planned at 39.660s came out at
        70.167s and parked at ``QC_FAILED``. An explicit ``split=2`` does not
        help; separate inputs do.

        **The pre-input seek is exact here, and that was checked rather than
        assumed.** The worry that ``-ss`` before ``-i`` lands on a keyframe -
        harmless for one clip, wrong for pieces that must butt up against each
        other - is not what this FFmpeg does: it decodes from the keyframe and
        discards. The same span taken both ways is the same 420 frames at
        ``psnr=inf``, every frame. So each input carries ``-ss``/``-t`` and the
        graph does no cutting at all.

        A piece keeps its own audio, so the graph concatenates ``v=1:a=1`` and
        the joins are audible. That is stated in the plan's own disclosure
        rather than hidden here.
        """
        plan = request.plan
        reframe = next((op for op in plan.ops if isinstance(op, Reframe)), None)
        if reframe is None:
            raise ProviderError(
                "An assembled plan must reframe, so its pieces can be joined",
                renderer=RENDERER_ID,
                output_key=request.output_key,
                remediation="the planner adds a Reframe for every type but D_NO_MODIFICATION",
            )
        # **The watermark, which this path refused until an advertiser required
        # one.** The refusal read "an image overlay is a second input, and
        # mixing that with N source inputs means index arithmetic nobody would
        # get right twice", and it was the correct call while nothing needed
        # it. What made it needed was a Call of Duty brief whose
        # ``watermark_required`` is true and whose footage is a montage - so
        # every clip for it takes this path, and the alternative was a campaign
        # CROS could cut and could not legally publish.
        #
        # The arithmetic the comment feared is one number in one place: the
        # cuts occupy inputs ``0..count-1`` because they are appended in order
        # above, so the mark is ``count``. It is composited *after* the join,
        # which is also the only correct place for it - a mark burned per piece
        # would be five marks fading in and out of one clip.
        watermark = _first_overlay(plan)

        rate = plan.fps
        if rate is None:
            raise ProviderError(
                "An assembled plan must state a frame rate, so its pieces can be joined",
                renderer=RENDERER_ID,
                output_key=request.output_key,
                remediation="the planner takes it from the template or the render policy",
            )

        # One input per *cut*, even when four of them come from one file, and
        # the span is taken on the input rather than in the graph. See the
        # docstring: two ``trim`` filters sharing one input do not both hold.
        argv: list[str] = []
        for cut in plan.cuts:
            argv += [
                "-ss",
                str(cut.start_s),
                "-t",
                str(cut.duration_s),
                "-i",
                str(staged[cut.source_storage_key]),
            ]
        if watermark is not None:
            # Last, so its index is exactly the number of cuts. Adding it here
            # rather than beside the cuts is what keeps that true.
            argv += ["-i", str(self._stage(watermark.storage_key, work / "watermark"))]

        with_audio = plan.expects_audio
        segments: list[str] = []
        labels: list[str] = []
        for position in range(len(plan.cuts)):
            # The input is already the span, so there is nothing left to cut:
            # ``-ss``/``-t`` delivered it and the timestamps start at zero.
            # ``fps`` and ``format`` are not decoration. ``concat`` joins
            # streams that agree on size, sample aspect, pixel format *and*
            # frame rate, and pieces of a real edit come from files that agree
            # on none of them. Every normalisation happens per piece, before
            # the join, because after it there is nothing left to reconcile.
            # Pace first, then reframe, then agree on pixel format. The reframe
            # is its own set of chains because a blurred fill needs the stream
            # in two places at once, which a linear chain cannot do.
            segments.append(f"[{position}:v]setpts=PTS-STARTPTS,fps={rate}[t{position}]")
            segments.extend(
                _reframe_chains(
                    reframe,
                    source=f"t{position}",
                    sink=f"r{position}",
                    sigma=self._policy.output.blur_fill_sigma,
                    # This cut's own path, on this cut's own clock. The inputs
                    # were seeked, so every piece's timeline starts at zero and
                    # a path from another piece would be a path into the wrong
                    # part of a different file.
                    path=plan.cuts[position].crop_path,
                    eval_suffix=self._crop_eval,
                    tiles=plan.cuts[position].tiles,
                )
            )
            # The punch-in, between the reframe and the join. Per cut and on
            # the cut's own clock, like the crop path beside it - and before
            # the concat, so the captions burned over the finished clip are
            # never inside a frame that is moving under them.
            zoom = _zoom_filter(
                plan.cuts[position].zoom_path,
                rate,
                width=reframe.width,
                height=reframe.height,
            )
            segments.append(
                f"[r{position}]{zoom + ',' if zoom else ''}format=yuv420p,setsar=1[v{position}]"
            )
            labels.append(f"[v{position}]")
            if with_audio:
                segments.append(f"[{position}:a]asetpts=PTS-STARTPTS[a{position}]")
                labels.append(f"[a{position}]")

        count = len(plan.cuts)
        joined = "".join(labels)
        audio_label = "[acat]"
        if with_audio:
            segments.append(f"{joined}concat=n={count}:v=1:a=1[vcat][acat]")
            # **Inside the graph, not as ``-af``.** FFmpeg refuses simple
            # filtering on a stream that came out of a complex graph - "Simple
            # and complex filtering cannot be used together for the same
            # stream" - and the single-cut path's ``-af`` is exactly that. The
            # loudness target is the same one; only where it is applied moves.
            normalise = _first_normalise(plan)
            if normalise is not None:
                rate = self._policy.encode.audio_sample_rate_hz
                segments.append(f"[acat]{_loudnorm(normalise.target_lufs, rate)}[anorm]")
                audio_label = "[anorm]"
        else:
            segments.append(f"{joined}concat=n={count}:v=1:a=0[vcat]")

        # Everything the plan lists after the reframe - the fixed overlays -
        # applies to the joined clip, which is what those operations describe:
        # a code burned once in the corner, not once per piece.
        tail = self._post_join_chain(request, work=work)
        if tail:
            segments.append(f"[vcat]{tail}[out]")
            video_label = "[out]"
        else:
            video_label = "[vcat]"

        if watermark is not None:
            # After the text, not before it: the mark is the last thing over
            # the picture, so a template whose overlay and watermark share a
            # corner shows the mark rather than half of each.
            segments.append(
                f"[{count}:v]scale=iw*{watermark.scale_ratio}:-1,"
                "format=rgba,"
                f"colorchannelmixer=aa={watermark.opacity}[mark]"
            )
            x, y = _OVERLAY_XY[watermark.position]
            segments.append(f"{video_label}[mark]overlay={x}:{y}[marked]")
            video_label = "[marked]"

        argv += ["-filter_complex", ";".join(segments), "-map", video_label]
        if with_audio:
            argv += ["-map", audio_label]
        return argv

    def _post_join_chain(self, request: RenderRequest, *, work: Path) -> str:
        """The filters that run after the pieces are joined.

        The reframe is not among them - it ran per piece, because concat
        demands it - and neither is the trim, which the graph performed. What
        is left belongs to the finished clip: the fixed text a template burns
        on, and the captions.

        Captions are here rather than refused as of 2026-08-27. They run after
        the join for the reason they could not run before it: their cues are
        timed against the *finished* clip, which is the only clock that exists
        once four cuts from two files are one video. The caller does that
        arithmetic in ``cros.core.render.captions``; what reaches this point is
        already on the right timeline, which is why the same filter serves both
        shapes of clip.
        """
        filters: list[str] = []
        for op in request.plan.ops:
            if isinstance(op, Assemble | Reframe | Overlay | NormaliseAudio):
                continue
            if isinstance(op, BurnCaptions):
                filters.append(self._captions_filter(op, request, work=work))
            elif isinstance(op, BurnHookCard):
                filters.append(self._hook_card_filter(op, request.plan, work=work))
            elif isinstance(op, DrawText):
                filters.append(self._draw_text_filter(op, request.plan, work=work))
            else:
                raise ProviderError(
                    "This operation cannot follow an assembly",
                    renderer=RENDERER_ID,
                    operation=getattr(op, "kind", type(op).__name__),
                    remediation=(
                        "the union of operations is closed and every member of it is "
                        "handled above or before the join; nothing should reach here"
                    ),
                )
        return ",".join(filters)

    def _video_chain(self, request: RenderRequest, *, work: Path) -> str:
        """The linear filters, in the order the plan lists its operations.

        Order is the plan's, not this module's: a watermark sized against the
        output frame has to come after the reframe, and the plan already says so.

        A ``BLUR`` reframe is **not** among them and is not an omission: it
        needs the stream in two places at once, which is a graph rather than a
        chain, so :meth:`_single_source_graph` builds it and this returns what
        runs after it.
        """
        filters: list[str] = []
        for op in request.plan.ops:
            if isinstance(op, Trim | Overlay | NormaliseAudio):
                continue  # handled outside the -vf chain
            if isinstance(op, Reframe):
                # The zoom goes where the reframe is, whether or not the
                # reframe itself is in this chain: a blurred fill is built as a
                # graph and hands its result back here, and the punch belongs
                # immediately after it either way - after the frame is its
                # final size, before anything is burned onto it.
                zoom = _zoom_filter(
                    _single_zoom(request.plan),
                    request.plan.fps,
                    width=op.width,
                    height=op.height,
                )
                if op.fit is FitMode.BLUR:
                    if zoom:
                        filters.append(zoom)
                    continue
                filters.append(_reframe_filter(op, _single_path(request.plan), self._crop_eval))
                if zoom:
                    filters.append(zoom)
            elif isinstance(op, BurnCaptions):
                filters.append(self._captions_filter(op, request, work=work))
            elif isinstance(op, BurnHookCard):
                filters.append(self._hook_card_filter(op, request.plan, work=work))
            elif isinstance(op, DrawText):
                filters.append(self._draw_text_filter(op, request.plan, work=work))
            else:  # pragma: no cover - the union is closed; this is the guard
                raise ProviderError(
                    "This renderer does not implement an operation in the plan",
                    renderer=RENDERER_ID,
                    operation=getattr(op, "kind", type(op).__name__),
                )
        return ",".join(filters)

    def _single_source_graph(
        self,
        fill: Reframe | None,
        video_chain: str,
        watermark: Overlay | None,
        path: Sequence[FramePoint] = (),
        tiles: TileBand | None = None,
    ) -> str:
        """One cut as a ``filter_complex``, for the two cases ``-vf`` cannot do.

        ``-vf`` takes a linear chain. A watermark needs a second input and a
        blurred fill needs the stream split in two, so either one turns the whole
        thing into a graph - and both together compose here rather than in two
        places that would have to agree.

        Until 2026-08-27 the fill case did not exist at all: ``BLUR`` reached
        ``_reframe_filter``, which raises, so the mode worked on an *edit* - the
        assembly path builds its own graph - and failed on a single cut. Nothing
        caught it because no template had asked for both at once.
        """
        if fill is None:
            base = f"[0:v]{video_chain}[base]" if video_chain else "[0:v]null[base]"
        else:
            chains = _reframe_chains(
                fill,
                source="0:v",
                sink="fill",
                sigma=self._policy.output.blur_fill_sigma,
                path=path,
                eval_suffix=self._crop_eval,
                tiles=tiles,
            )
            tail = f"[fill]{video_chain}[base]" if video_chain else "[fill]null[base]"
            base = ";".join([*chains, tail])

        if watermark is None:
            return f"{base};[base]null[out]"

        mark = (
            f"[1:v]scale=iw*{watermark.scale_ratio}:-1,"
            "format=rgba,"
            f"colorchannelmixer=aa={watermark.opacity}[mark]"
        )
        x, y = _OVERLAY_XY[watermark.position]
        return f"{base};{mark};[base][mark]overlay={x}:{y}[out]"

    def _captions_filter(self, op: BurnCaptions, request: RenderRequest, *, work: Path) -> str:
        if not request.captions:
            raise ProviderError(
                "The plan burns captions and no cues were supplied",
                renderer=RENDERER_ID,
                output_key=request.output_key,
                remediation="pass the transcript cues covering the clip's span",
            )
        # A trim's cues arrive on the *source's* clock and have to be rebased
        # onto the cut. An assembly's arrive already on the finished clip's,
        # because only the caller knows the order its pieces play in and it did
        # the arithmetic there (``cros.core.render.captions``). Subtracting a
        # trim start that does not exist is why this is a branch and not a
        # default of zero: the plan says which of the two this is.
        trim = next((op for op in request.plan.ops if isinstance(op, Trim)), None)
        start = trim.start_s if trim is not None else Decimal("0")
        (work / CAPTIONS_FILE).write_text(
            _ass(
                request.captions,
                offset_s=start,
                op=op,
                width=request.plan.width,
                height=request.plan.height,
                font_name=self._caption_font,
                margin_v=_caption_margin(op.position, request.plan.height, self._policy),
            ),
            encoding="utf-8",
        )
        # The bare filename, and FFmpeg runs with the workspace as its working
        # directory. See ``_NO_PATHS_IN_THE_GRAPH``.
        return f"ass={CAPTIONS_FILE}"

    def _hook_card_filter(self, op: BurnHookCard, plan: RenderPlan, *, work: Path) -> str:
        """The opening card, as a subtitle file with exactly one cue in it.

        **libass and not ``drawtext``, and the reason is the words.** A hook is
        a sentence somebody wrote and ``drawtext`` draws one unwrapped line: the
        overlay path shrinks its text until a discount code fits, which is right
        for a code and would set a hook at eight points. This needs wrapping,
        a box behind it and a start and an end, and the caption path already has
        all three - so the card is one cue with its own style rather than a
        second implementation of them.

        **Its clock starts at zero and there is no offset to apply**, unlike a
        trim's captions. The card is timed against the finished clip from the
        beginning of it, which is the same instant in both shapes: a trim's
        frames reach the filters rebased by the input seek, an assembly's by the
        concat. Passing ``offset_s`` here would subtract a source's start from a
        time that was never on a source's clock.
        """
        (work / HOOK_FILE).write_text(
            _hook_ass(
                op,
                width=plan.width,
                height=plan.height,
                font_name=self._caption_font,
                margin_v=_caption_margin(op.position, plan.height, self._policy),
            ),
            encoding="utf-8",
        )
        return f"ass={HOOK_FILE}"

    def _draw_text_filter(self, op: DrawText, plan: RenderPlan, *, work: Path) -> str:
        if not self._font_path:
            raise ProviderUnavailableError(
                "No font is configured, so fixed text cannot be burned in",
                renderer=RENDERER_ID,
                remediation=(
                    "set CROS_FFMPEG_FONT_PATH to a .ttf on this machine; without it "
                    "the overlay would be silently missing from the clip"
                ),
            )
        # Copied in beside the caption file, for the same reason.
        destination = work / FONT_FILE
        if not destination.exists():
            try:
                shutil.copyfile(self._font_path, destination)
            except OSError as exc:
                raise ProviderUnavailableError(
                    "The configured font cannot be read",
                    renderer=RENDERER_ID,
                    font_path=self._font_path,
                    error=str(exc),
                ) from exc
        lines, points = _wrapped(
            op.text, asked=_font_points(op.font_size_ratio, plan.height), width=plan.width
        )
        # **From a file, never inline.** Inside a quoted filtergraph value a
        # backslash does not escape a quote, it is a literal backslash and the
        # quote still ends the value - so the brief's own "There's a whole show
        # business mode..." swallowed the rest of the graph and FFmpeg refused
        # the plan (2026-11-01). A file needs no escaping at all, which is why
        # the hook card already went through one.
        #
        # **One drawtext per line**, each centred on its own: FFmpeg 5.1 (the
        # image's) has no ``text_align``, and one multi-line block centres the
        # block while leaving its lines ragged on the left.
        step = int(points * _LINE_HEIGHT)
        filters = []
        for index, line in enumerate(lines):
            text_file = f"text-{hashlib.sha256(line.encode()).hexdigest()[:12]}.txt"
            (work / text_file).write_text(line, encoding="utf-8")
            filters.append(
                "drawtext="
                f"fontfile={FONT_FILE}:"
                # **Expansion off, and it is not optional.** drawtext otherwise
                # reads ``%`` as the start of a ``%{...}`` expansion, which is how
                # "Get 20% off" - a required overlay from a real brief - produced
                # a graph that parsed and rendered nothing. An overlay is fixed
                # text a template states, so ``%{gmtime}`` gets those characters.
                "expansion=none:"
                f"textfile={text_file}:"
                f"fontsize={points}:"
                f"fontcolor={_ffmpeg_colour(op.text_colour)}:"
                # **An outline, always, and its colour is derived rather than
                # configured.** A template cannot name the colour of the footage
                # underneath it, which changes every frame; the first real render
                # put white on the blurred white of a screen recording.
                f"borderw={max(2, points // 12)}:"
                f"bordercolor={_contrast_colour(op.text_colour)}:"
                "x=(w-text_w)/2:"
                f"y={_line_y(op.position, self._policy, index=index, count=len(lines), step=step)}"
            )
        return ",".join(filters)

    # --- Running and measuring ----------------------------------------------

    def _probe_file(self, path: Path) -> MediaProbe:
        self._require_binary(self._ffprobe, "ffprobe")
        completed = self._runner(
            [
                self._ffprobe,
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            self._timeout_s,
        )
        if completed.returncode != 0:
            raise ProviderError(
                "ffprobe could not read the file",
                renderer=RENDERER_ID,
                path=str(path),
                stderr=_tail(completed.stderr),
            )
        try:
            document = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise ProviderError(
                "ffprobe returned something that is not JSON",
                renderer=RENDERER_ID,
                path=str(path),
                error=str(exc),
            ) from exc

        streams = document.get("streams", [])
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
        if video is None:
            raise ProviderError(
                "The file has no video stream",
                renderer=RENDERER_ID,
                path=str(path),
            )

        return MediaProbe(
            duration_s=_duration_of(document, video),
            width=int(video["width"]),
            height=int(video["height"]),
            size_bytes=path.stat().st_size,
            has_audio=audio is not None,
            video_codec=video.get("codec_name"),
            audio_codec=None if audio is None else audio.get("codec_name"),
            fps=_frame_rate(video),
        )

    def _stage(self, storage_key: str, destination: Path) -> Path:
        """Copy an object out of storage onto local disk for FFmpeg to open."""
        try:
            with destination.open("wb") as handle:
                shutil.copyfileobj(self._storage.get(storage_key), handle, _COPY_CHUNK_BYTES)
        except OSError as exc:
            raise ProviderError(
                "Cannot stage media for rendering",
                renderer=RENDERER_ID,
                storage_key=storage_key,
                error=str(exc),
            ) from exc
        return destination

    def _require_binary(self, path: str, name: str) -> None:
        if shutil.which(path) is None and not os.path.isfile(path):
            raise ProviderUnavailableError(
                f"{name} is not on this machine, so nothing can be rendered",
                renderer=RENDERER_ID,
                looked_for=path,
                remediation=(
                    f"install FFmpeg and put {name} on PATH, or set the path explicitly; "
                    "the container image already carries it"
                ),
            )


# =============================================================================
# Filter fragments
# =============================================================================


def _reframe_filter(op: Reframe, path: Sequence[FramePoint] = (), eval_suffix: str = "") -> str:
    """Scale then crop, or scale then pad. Never scale alone: that distorts.

    Linear, so it composes inside any chain. :attr:`FitMode.BLUR` cannot be
    expressed this way - it needs the stream in two places at once - and has
    :func:`_reframe_chains` instead.

    ``path`` moves the crop. It is ignored by ``PAD``, which removes nothing and
    so has nothing to place.
    """
    if op.fit in (FitMode.BLUR, FitMode.STACK):
        raise ProviderError(
            f"A {op.fit.value} reframe is a graph, not a filter chain",
            renderer=RENDERER_ID,
            remediation="build it with _reframe_chains",
        )
    if op.fit is FitMode.CROP:
        return (
            f"scale={op.width}:{op.height}:force_original_aspect_ratio=increase,"
            f"crop={op.width}:{op.height}{_crop_placement(path, eval_suffix)}"
        )
    return (
        f"scale={op.width}:{op.height}:force_original_aspect_ratio=decrease,"
        f"pad={op.width}:{op.height}:(ow-iw)/2:(oh-ih)/2:color={_ffmpeg_colour(op.background)}"
    )


def _reframe_chains(
    op: Reframe,
    *,
    source: str,
    sink: str,
    sigma: int,
    path: Sequence[FramePoint] = (),
    eval_suffix: str = "",
    tiles: TileBand | None = None,
) -> list[str]:
    """Reframing as one or more labelled chains, whatever the fit mode.

    For ``CROP`` and ``PAD`` this is the linear filter above wrapped in labels.
    For ``BLUR`` it is the four-chain graph that makes the mode possible: the
    stream is split, one copy is scaled *up* to fill the frame and blurred into
    a background, the other is scaled *down* so all of it is visible, and the
    second is laid over the first.

    ``sigma`` is deliberately large. A lightly blurred background reads as a
    second video the viewer keeps trying to watch; a heavy one reads as colour,
    which is the whole point of putting it there.
    """
    if op.fit is FitMode.STACK:
        band = tiles if tiles is not None else op.tiles
        if band is not None:
            return _stack_chains(op, band, source=source, sink=sink)
        # **This cut is not a two-shot and the others are.** One recording cuts
        # between a video call and a full-frame graphic, so a clip legitimately
        # holds both - and stacking the halves of a graphic gives two
        # unreadable columns. The fill is what every clip did before stacking
        # existed, and it is right for exactly the footage stacking is wrong
        # for.
        op = replace(op, fit=FitMode.BLUR)
    if op.fit is not FitMode.BLUR:
        return [f"[{source}]{_reframe_filter(op, path, eval_suffix)}[{sink}]"]

    # The foreground is scaled by *width* and then cropped back, rather than
    # fitted inside the frame. At zoom 1 the two are the same thing for a
    # landscape source; above it they are not, and the difference is the point:
    # fitting can only ever fill the frame's narrower dimension, so a 16:9
    # recording fits at 32% of a 9:16 frame's height however the filter is
    # written. Drawing it wider and cropping is the only way the picture gets
    # bigger, and ``crop=min(iw,W)`` is what keeps a portrait source - already
    # taller than wide - from being cropped to nothing.
    drawn = _even(op.width * op.zoom)
    return [
        f"[{source}]split=2[{sink}_bg][{sink}_fg]",
        (
            f"[{sink}_bg]scale={op.width}:{op.height}:force_original_aspect_ratio=increase,"
            f"crop={op.width}:{op.height},gblur=sigma={sigma}[{sink}_bgb]"
        ),
        # **The path applies here too, and this is where it earns the most.**
        # A fill at zoom 1.8 draws the source 80% wider than the frame and crops
        # the difference away - 44% of the width, always the same 44%, the left
        # and right edges. That is the mode the current campaign's footage uses,
        # so it is the crop most likely to be removing the thing the clip is
        # about. The background copy is deliberately left centred: it is blurred
        # past legibility and moving it would only make the blur swim.
        (
            f"[{sink}_fg]scale={drawn}:-2,"
            f"crop='min(iw,{op.width})':'min(ih,{op.height})'"
            f"{_crop_placement(path, eval_suffix)}[{sink}_fgs]"
        ),
        f"[{sink}_bgb][{sink}_fgs]overlay=(W-w)/2:(H-h)/2[{sink}]",
    ]


@lru_cache(maxsize=4)
def _crop_eval_suffix(ffmpeg_path: str) -> str:
    """``:eval=frame`` where ``crop`` has that option, and nothing where it does
    not - **asked of the binary, because the two answers are both wrong on the
    other build.**

    This project has already been bitten once by the gap between the container's
    FFmpeg 5.1 and the host's 9.0, and a moving crop lands on it squarely:

    * on **5.1**, ``crop`` evaluates ``x`` once at initialisation unless told
      otherwise, so omitting the option leaves the crop wherever the path says
      it is at ``t=0`` and never moves it. The clip renders, passes QC, and is a
      still crop in the right place. That failure is invisible in every record.
    * on **9.0**, the option was removed - the expressions are per-frame
      now - and passing it fails the whole render with ``Error applying option
      'eval' to filter 'crop': Option not found``.

    So the binary is asked, once per path, and the answer is cached for the
    life of the process. A build that does not list the option is a build that
    does not need it: ``crop`` has had ``eval`` since 2013, so its absence means
    the newer behaviour rather than an older one.

    A probe that cannot run is treated as "no option", which is the safer of the
    two: a still crop is a worse clip, and a failed option is no clip at all.
    """
    try:
        completed = subprocess.run(  # noqa: S603 - argv is a list, never a shell string
            [ffmpeg_path, "-hide_banner", "-h", "filter=crop"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):  # pragma: no cover - defensive
        logger.warning("ffmpeg.crop_eval_probe_failed", ffmpeg=ffmpeg_path)
        return ""
    listed = any(line.strip().startswith("eval ") for line in (completed.stdout or "").splitlines())
    logger.info("ffmpeg.crop_eval_probed", ffmpeg=ffmpeg_path, supports_eval=listed)
    return ":eval=frame" if listed else ""


def _crop_placement(path: Sequence[FramePoint], eval_suffix: str = "") -> str:
    """``crop``'s ``x`` for a path, or nothing at all for a centred crop.

    **Nothing at all is the important half.** ``crop`` centres by default, and
    emitting an expression that evaluates to the centre would be the same
    picture through a slower filter - and, worse, a different filtergraph string
    for a clip that is identical to one rendered last week. An empty path
    produces an empty string.

    The expression itself is a piecewise-linear interpolation of the path in
    ``t``, wrapped so that FFmpeg does the pixel arithmetic:

    - ``in_w`` is the width *after* the scale, which the graph knows and the
      planner does not, so the fraction is multiplied by it here rather than
      resolved to pixels at planning time;
    - ``out_w/2`` turns a centre into a left edge;
    - ``clip(..., 0, in_w-out_w)`` keeps the window inside the picture, which is
      what makes a path near an edge safe to state: the planner may ask for a
      crop centred at 0.95 and get the rightmost crop that exists.

    ``eval_suffix`` carries ``:eval=frame`` on the builds that need it - see
    :func:`_crop_eval_suffix`, where the whole of that trap is written down.
    """
    if not path:
        return ""
    return f":x='clip(({_path_expression(path)})*in_w-out_w/2,0,in_w-out_w)'{eval_suffix}"


def _zoom_filter(path: Sequence[ZoomPoint], fps: int | None, *, width: int, height: int) -> str:
    """``zoompan`` for a zoom path, or nothing at all.

    **Nothing at all is the important half**, exactly as with
    :func:`_crop_placement`: a path that never leaves 1 is the picture it
    already was through a filter that resamples it, and an empty path has to
    produce an empty string so a clip rendered today is byte-for-byte the one
    rendered last week.

    Three things about this filter are traps, and all three are load-bearing:

    * **``d=1``.** The default is 90, which makes ``zoompan`` emit ninety
      frames per input frame. Left alone it does not fail; it produces a clip
      running at a thirtieth speed with the audio still at the right length.
    * **``fps``.** The default is 25. On a 30fps output that silently retimes
      the video against its own audio, and the drift grows with the clip - the
      kind of defect that passes QC because every frame in it is correct.
      ``None`` here is *not* a rate to guess at: a plan that does not state one
      keeps whatever the source runs at, which is not knowable at this point,
      so no zoom is emitted at all.
    * **``s``.** ``zoompan`` scales *from the size it is given* and pads to
      ``s`` if they disagree. Every reframe in this module ends at the output
      frame, so ``s`` is that frame and the geometry closes.

    **It runs after the reframe and before the captions**, which is where the
    two constraints meet. After the reframe, because that is the only point
    where the stream's size is known rather than an expression in ``iw`` - the
    fill chain crops with ``min(iw, W)`` and its output height depends on the
    source. Before the captions, because a punch-in that zoomed the burned
    words as well would be a caption that drifts off its own safe area.

    The cost of that placement is honest and small: the punch upscales a frame
    that is already at output resolution, so a 1.12 push is a 12% enlargement.
    At the sizes short-form runs at, that is the same softness a hardware
    punch-in has, and it buys geometry that is correct on every fit mode.
    """
    if fps is None or not path or all(point.scale == 1 for point in path):
        return ""
    return (
        f"zoompan=z='{_zoom_expression(path, fps)}'"
        # Centred on the frame it was handed, so the punch tightens on whatever
        # the crop path already chose rather than pulling away from it.
        ":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
        f":d=1:s={width}x{height}:fps={fps}"
    )


def _zoom_expression(path: Sequence[ZoomPoint], fps: int) -> str:
    """The zoom as a scale factor, in ``zoompan``'s own clock.

    Built from the end backwards, like :func:`_path_expression`, so each ``if``
    wraps the rest and the nesting terminates in the final point's value.

    ``on/fps`` and not ``t``: ``zoompan`` counts *output frames* and the time
    variables it exposes have changed across the versions this project runs -
    the container is on FFmpeg 5.1 and the host on 9.0, which is the same gap
    that produced the ``crop:eval`` trap. The frame counter is on both.
    """
    clock = f"(on/{fps})"
    expression = str(path[-1].scale)
    for earlier, later in reversed(list(pairwise(path))):
        span = later.at_s - earlier.at_s
        if span <= 0:
            # Two points at one instant is a step rather than a ramp, and
            # dividing by the gap between them would divide by zero.
            segment = str(later.scale)
        else:
            rise = later.scale - earlier.scale
            segment = f"{earlier.scale}+({rise})*({clock}-{earlier.at_s})/{span}"
        expression = f"if(lt({clock},{later.at_s}),{segment},{expression})"
    return f"if(lt({clock},{path[0].at_s}),{path[0].scale},{expression})"


def _path_expression(path: Sequence[FramePoint]) -> str:
    """The path as a fraction of the width, in ``t``.

    Built from the end backwards so that each ``if`` wraps the rest, which is
    what makes the nesting terminate in the final point's value rather than in a
    default nobody chose. Before the first point and after the last, the
    expression holds - a crop does not extrapolate.
    """
    expression = str(path[-1].centre_x)
    for earlier, later in reversed(list(pairwise(path))):
        span = later.at_s - earlier.at_s
        if span <= 0:
            # Two points at the same instant is a step rather than a slide, and
            # dividing by the gap between them would be a division by zero.
            segment = str(later.centre_x)
        else:
            rise = later.centre_x - earlier.centre_x
            segment = f"{earlier.centre_x}+({rise})*(t-{earlier.at_s})/{span}"
        expression = f"if(lt(t,{later.at_s}),{segment},{expression})"
    return f"if(lt(t,{path[0].at_s}),{path[0].centre_x},{expression})"


def _stack_chains(op: Reframe, tiles: TileBand, *, source: str, sink: str) -> list[str]:
    """Two tiles side by side, drawn one above the other and filling the frame.

    Each tile is taken out of the band, cropped to the *output half's* aspect
    and scaled to it, so the finished frame is exactly ``width x height`` with
    no bars anywhere. On a 1080x1920 output each half is 1080x960, which is 9:8
    - a wide tile of a person centred in it crops to that with the person still
    centred, which is the whole reason this composition works on video calls.

    **Everything is an expression in ``iw``/``ih`` rather than a pixel.** The
    band is a fraction of the source and the plan does not carry the source's
    geometry; letting FFmpeg resolve it against the actual input is both shorter
    and correct for a re-export at a different resolution.

    The second ``crop`` is what makes the tile the right shape. Without it a
    1.89:1 tile scaled into a 1.125:1 half would be squashed, which is the one
    thing :class:`FitMode` refuses to do anywhere.
    """
    half = op.height // 2
    aspect = Decimal(op.width) / Decimal(half)
    top, height = tiles.top, tiles.height

    def tile(x: str, width: str) -> str:
        return (
            f"crop={width}:ih*{height}:{x}:ih*{top},"
            f"crop='min(iw,ih*{aspect})':ih,"
            f"scale={op.width}:{half}"
        )

    return [
        f"[{source}]split=2[{sink}_a][{sink}_b]",
        f"[{sink}_a]{tile('0', f'iw*{tiles.seam}')}[{sink}_t]",
        f"[{sink}_b]{tile(f'iw*{tiles.seam}', f'iw*{1 - tiles.seam}')}[{sink}_u]",
        f"[{sink}_t][{sink}_u]vstack=inputs=2[{sink}]",
    ]


def _even(value: Decimal) -> int:
    """The nearest even integer at or below ``value``.

    H.264 with 4:2:0 chroma cannot encode an odd dimension, and ``scale`` is
    being given an explicit width here rather than the ``-2`` that would round
    for us - ``-2`` is on the height, which is the one deriving from the aspect
    ratio.
    """
    whole = int(value)
    return whole - (whole % 2)


def _blurred_fill(plan: RenderPlan) -> Reframe | None:
    """The plan's reframe when it needs a graph rather than a linear chain.

    Both fills that split the stream: the blur puts one copy behind another, and
    the stack puts one tile above another. Named for the first because it was
    the first, and kept as one function because the caller's question is the
    same either way - "does this reframe need the stream in two places at once".
    """
    return next(
        (
            op
            for op in plan.ops
            if isinstance(op, Reframe) and op.fit in (FitMode.BLUR, FitMode.STACK)
        ),
        None,
    )


def _ass(
    cues: Sequence[CaptionCue],
    *,
    offset_s: Decimal,
    op: BurnCaptions,
    width: int,
    height: int,
    font_name: str,
    margin_v: int,
) -> str:
    """The cues as an ASS script, written rather than converted.

    Two reasons it is not a SubRip file with ``force_style``:

    **Font size only means something against a resolution.** libass scales
    ``FontSize`` against the script's ``PlayResY``, which defaults to 288 when
    nothing declares one - so a template asking for 4.5% of the height got 30%
    of it, and the first real render came out with three words filling the
    frame. Declaring ``PlayResX/Y`` as the output frame makes the ratio mean
    exactly what the template says.

    **Braces are code in this format.** ``{...}`` is an override block: text
    from a transcript could otherwise reposition, recolour or hide itself. They
    are replaced with parentheses on the way in, which changes a character
    nobody types in speech and closes the injection.

    Times are rebased onto the clip. The transcript's times are the source's,
    and a caption file with source timestamps puts every line on screen minutes
    after the words were said.

    ``margin_v`` is the caller's because it comes from the render policy's safe
    bands, and this function has no policy. It used to be a sixteenth of the
    height computed here - which is *inside* the band the platform's own
    interface covers, so the burned line CROS was most confident about sat
    underneath TikTok's caption stack. ``drawtext`` had already been moved out
    of that band; libass had not, and the two disagreed about where the bottom
    of a frame is.
    """
    size = _font_points(op.font_size_ratio, height)
    side_margin = max(1, width // 20)
    header = _ass_header(
        width=width,
        height=height,
        font_name=font_name,
        size=size,
        text_colour=op.text_colour,
        box_colour=op.box_colour,
        position=op.position,
        side_margin=side_margin,
        margin_v=margin_v,
    )
    per_line = _characters_per_line(
        width=width, side_margin=side_margin, size=size, ceiling=op.max_chars_per_line
    )
    lines: list[str] = []
    still = 0
    moving = 0
    for cue in cues:
        start = max(Decimal("0"), cue.start_s - offset_s)
        end = max(start, cue.end_s - offset_s)
        words = _shifted_words(cue, offset_s=offset_s, start=start, end=end)
        if op.style is CaptionStyle.WORD and words:
            moving += 1
            lines.extend(_word_events(words, op=op, per_line=per_line, start=start, end=end))
            continue
        still += 1
        for page_start, page_end, page in _pages(
            _wrap(_ass_text(cue.text), per_line), op.max_lines, start=start, end=end
        ):
            text = "\\N".join(page)
            lines.append(
                f"Dialogue: 0,{_ass_time(page_start)},{_ass_time(page_end)},Default,,0,0,0,,{text}"
            )
    if op.style is CaptionStyle.WORD and still:
        # Said out loud, because this is the failure that hides. A clip whose
        # transcript predates word timings renders perfectly, passes QC, and is
        # simply not the caption the template asked for - and the only place in
        # the whole run where that difference is visible is here.
        logger.warning(
            "ffmpeg.captions_not_timed_to_words",
            cues_without_words=still,
            cues_with_words=moving,
            remediation="re-transcribe the asset; word timings are stored per transcript",
        )
    return header + "\n".join(lines) + "\n"


def _shifted_words(
    cue: CaptionCue, *, offset_s: Decimal, start: Decimal, end: Decimal
) -> tuple[CueWord, ...]:
    """The cue's words on the same clock the cue has just been put on.

    ``offset_s`` is a trim's start, subtracted here for the reason it is
    subtracted from the cue itself: those times are the source file's. An
    assembly passes zero, having done its own arithmetic in
    :func:`cros.core.render.captions.retime`.

    Words are clamped into the cue's own window and never outside it. A
    highlight that began before its line appeared would be drawn on nothing.
    """
    shifted: list[CueWord] = []
    for word in cue.words:
        if not word.text.strip():
            continue
        word_start = max(start, min(end, word.start_s - offset_s))
        word_end = max(word_start, min(end, word.end_s - offset_s))
        shifted.append(CueWord(start_s=word_start, end_s=word_end, text=word.text))
    return tuple(shifted)


#: The shortest a single highlight may be on screen. Below it a word is not read
#: - it is a flicker, and worse than a flicker: the states either side of it are
#: drawn from the same page, so what a viewer sees is the whole caption
#: twitching rather than one word lighting up. Whisper routinely times an "a" or
#: an "of" at three hundredths of a second. Those words keep their place in the
#: line; what they lose is a highlight of their own, which merges into the word
#: before them.
_MIN_HIGHLIGHT_S: Final[Decimal] = Decimal("0.08")


def _word_events(
    words: Sequence[CueWord],
    *,
    op: BurnCaptions,
    per_line: int,
    start: Decimal,
    end: Decimal,
) -> list[str]:
    """One cue as a caption that follows the voice.

    **The shape of the output is the thing to understand.** ASS has no notion of
    "recolour this word now": a Dialogue line is a whole piece of text, on
    screen for a window. So a page of words that lights each of them in turn is
    emitted as *one Dialogue per word*, every one carrying the identical page
    text with a different word wrapped in a colour override. The text being
    identical is load-bearing - it is why the line does not move, wrap
    differently or re-centre as the highlight travels along it.

    **Nothing here divides a duration by a word count.** Every boundary is a
    word's own measured start, which is what makes this worth doing at all: a
    highlight interpolated across a sentence is right on the first word, wrong
    by the fourth, and reads as broken rather than as approximate.

    **Pages break on words, not on characters.** The still style wraps the
    segment's text and shares the cue's window between the screenfuls by
    character count, because that is the best available guess when nothing knows
    when anything was said. Here something does: a page ends where the next
    page's first word begins, exactly.
    """
    pages = _word_pages(words, per_line=per_line, max_lines=op.max_lines)
    events: list[str] = []
    for index, page in enumerate(pages):
        page_start = start if index == 0 else max(start, words[page[0][0]].start_s)
        if index + 1 == len(pages):
            page_end = end
        else:
            page_end = max(page_start, min(end, words[pages[index + 1][0][0]].start_s))
        events.extend(_page_events(words, page=page, op=op, start=page_start, end=page_end))
    return events


def _page_events(
    words: Sequence[CueWord],
    *,
    page: list[list[int]],
    op: BurnCaptions,
    start: Decimal,
    end: Decimal,
) -> list[str]:
    """Every state of one screenful, back to back with no gap between them.

    A state ends where the next one starts rather than where its own word stops
    being spoken, and that is deliberate: a word's measured end is where the
    *sound* stops, and leaving the page unlit through the pause after it makes
    the caption blink between every word. The highlight instead stays on the
    last word spoken until the next one begins, which is what a viewer reads as
    "he is still on that word".
    """
    #: ``None`` is the state before the page's first word is spoken: the line is
    #: up and nothing is lit yet. It exists only when there is silence at the
    #: front of the page, which the first page of a cue usually has.
    boundaries: list[tuple[int | None, Decimal]] = []
    if words[page[0][0]].start_s > start:
        boundaries.append((None, start))
    for line in page:
        for index in line:
            boundaries.append((index, min(end, max(start, words[index].start_s))))

    # **The word that loses its highlight is the short one, not the one after
    # it.** A state runs from its word's start to the next word's start, so a
    # boundary arriving too soon means the *previous* word had the short state.
    # Skipping the new boundary would leave that short word lit through its
    # neighbour - "a" holding the highlight while "lot" is spoken. Replacing the
    # entry instead hands the slot to the later word at the earlier time, which
    # lights it forty milliseconds early and never lights the word nobody can
    # read. Found by a test.
    kept: list[tuple[int | None, Decimal]] = []
    for lit, moment in boundaries:
        if kept and moment - kept[-1][1] < _MIN_HIGHLIGHT_S:
            kept[-1] = (lit, kept[-1][1])
            continue
        kept.append((lit, moment))

    events: list[str] = []
    for position, (lit, moment) in enumerate(kept):
        finish = kept[position + 1][1] if position + 1 < len(kept) else end
        if finish <= moment:
            continue
        events.append(
            f"Dialogue: 0,{_ass_time(moment)},{_ass_time(finish)},"
            f"Default,,0,0,0,,{_page_text(words, page=page, highlight=lit, op=op)}"
        )
    return events


def _page_text(
    words: Sequence[CueWord], *, page: list[list[int]], highlight: int | None, op: BurnCaptions
) -> str:
    """The page, with one word in the highlight colour and the rest in the
    template's own.

    The reset after the highlighted word is written explicitly rather than left
    to the style, because an override block in ASS runs to the end of the line:
    without it the highlight colour would carry through everything after the
    word instead of sitting on it.
    """
    lit = _ass_colour(op.highlight_colour)
    plain = _ass_colour(op.text_colour)
    rendered: list[str] = []
    for line in page:
        pieces: list[str] = []
        for index in line:
            text = _ass_text(words[index].text)
            pieces.append(f"{{\\c{lit}}}{text}{{\\c{plain}}}" if index == highlight else text)
        rendered.append(" ".join(pieces))
    return "\\N".join(rendered)


def _word_pages(
    words: Sequence[CueWord], *, per_line: int, max_lines: int
) -> list[list[list[int]]]:
    """The cue's words as screenfuls of lines, each line a list of indices.

    Indices rather than the words themselves, because the caller needs both the
    text and the timing of every one, and a page holding only text would have to
    find them again by position - which is the kind of thing that is correct
    until a sentence repeats a word.

    Wrapping is the greedy fill :func:`_wrap` does, on the same character
    budget, and a word longer than the budget takes a line to itself rather than
    being broken: a hyphen inserted into a caption is read as two words.
    """
    pages: list[list[list[int]]] = []
    page: list[list[int]] = []
    line: list[int] = []
    width = 0
    for index, word in enumerate(words):
        text = word.text.strip()
        if line and width + len(text) + 1 > per_line:
            page.append(line)
            line, width = [], 0
            if len(page) == max_lines:
                pages.append(page)
                page = []
        width += len(text) + (1 if line else 0)
        line.append(index)
    if line:
        page.append(line)
    if page:
        pages.append(page)
    return pages


def _ass_header(
    *,
    width: int,
    height: int,
    font_name: str,
    size: int,
    text_colour: str,
    box_colour: str,
    position: Position,
    side_margin: int,
    margin_v: int,
) -> str:
    """The script's declarations, shared by the captions and the opening card.

    Shared because both are libass and both have to declare the same two things
    or be wrong in the same two ways: the play resolution, without which a font
    ratio means a fraction of 288 rather than of the frame, and the opaque box,
    without which white text sits on whatever the footage happens to be.

    What is *not* shared is everything after it. See :func:`_hook_ass`.
    """
    return (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {width}\n"
        f"PlayResY: {height}\n"
        # 0 is libass's own balanced wrapping. For a caption it is the safety
        # net under the character cap - the cap keeps the line count
        # predictable, and this keeps a line from leaving the frame when the cap
        # is wrong, which it sometimes is, being a heuristic about glyph widths
        # rather than a measurement of them. For the card it is the *only*
        # wrapping there is, which is the point: nothing counts characters, so
        # nothing can drop any.
        "WrapStyle: 0\n"
        "ScaledBorderAndShadow: yes\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
        "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Default,{font_name},{size},{_ass_colour(text_colour)},"
        f"{_ass_colour(text_colour)},{_ass_colour(box_colour)},"
        # BorderStyle 3 is the opaque box the template asked for, and the
        # "Outline" value is its padding: at zero, libass draws no box at all
        # and the text is white on whatever happens to be behind it.
        f"{_ass_colour(box_colour)},0,0,0,0,100,100,0,0,3,{max(1, size // 10)},0,"
        f"{_ASS_ALIGNMENT[position]},{side_margin},{side_margin},{margin_v},1\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )


def _hook_ass(
    op: BurnHookCard,
    *,
    width: int,
    height: int,
    font_name: str,
    margin_v: int,
) -> str:
    """The opening card: one cue, from zero, and no pagination anywhere.

    **This is why the card does not go through :func:`_ass`.** That function
    wraps to a character count and then, when the wrap needs more lines than the
    template allows, continues onto a second screenful sharing the cue's time.
    For speech that is right - the words keep coming either way, and the
    alternative is the 65% of a transcript this renderer used to throw away. For
    a hook it is the wrong shape entirely: the viewer decides during the first
    screenful and never sees the second, so a card split in two is a promise
    made in half.

    So there is no character heuristic here at all. libass wraps the line to the
    frame it has been told the size of, every word is on screen at once, and the
    only thing bounding the length is the policy's reading rate - which bounds
    what can be *read* rather than what fits, and is the smaller of the two.
    """
    size = _font_points(op.font_size_ratio, height)
    header = _ass_header(
        width=width,
        height=height,
        font_name=font_name,
        size=size,
        text_colour=op.text_colour,
        box_colour=op.box_colour,
        position=op.position,
        side_margin=max(1, width // 20),
        margin_v=margin_v,
    )
    # Zero, not the trim's start: the card was never on a source's clock. Its
    # ``end_s`` is on the finished clip's, which begins at zero in both shapes.
    line = (
        f"Dialogue: 0,{_ass_time(Decimal(0))},{_ass_time(op.end_s)},"
        f"Default,,0,0,0,,{_ass_text(op.text)}"
    )
    return header + line + "\n"


#: Average glyph advance of a bold sans, as a fraction of the point size.
#: Measured rather than looked up: the required overlay was rendered in the
#: container's own DejaVu Sans Bold at 40, 44, 48, 52 and 56 points on a
#: 1080-wide frame, and its thirty characters reached the edges at 56 - which is
#: 36 pixels each, or 0.64 of the size. The textbook 0.5 describes a regular
#: face and is what let the first fix through still clipped.
_AVERAGE_ADVANCE: Final[Decimal] = Decimal("0.64")

#: How much of the frame width burned text may occupy, leaving a margin at both
#: ends so a centred line does not touch the edges it is centred between.
_USABLE_WIDTH: Final[Decimal] = Decimal("0.92")


#: Baseline to baseline, as a multiple of the point size.
_LINE_HEIGHT: Final[Decimal] = Decimal("1.25")
#: Shrinking below this share of the asked size wraps instead. A code or a
#: handle shrinks a little and stays on its line; a sentence from a brief does
#: not shrink to 25 points on a 1080 frame, which is what "There's a whole show
#: business mode in STRANGER THAN HEAVEN!?" did on 2026-11-01.
_WRAP_BELOW: Final[Decimal] = Decimal("0.60")
_MAX_LINES: Final[int] = 3


def _wrapped(text: str, *, asked: int, width: int) -> tuple[tuple[str, ...], int]:
    """The fewest lines, split at spaces only, that keep the text readable.

    One line whenever shrinking keeps it at 60% of the asked size or
    more - every code and handle - so a code is never broken across lines. Only
    at spaces, and never inside a word, for the same reason.
    """
    best: tuple[tuple[str, ...], int] = ((text,), _fitted_points(text, asked=asked, width=width))
    for count in range(1, _MAX_LINES + 1):
        lines = tuple(
            textwrap.wrap(
                text,
                width=max(1, -(-len(text) // count)),
                break_long_words=False,
                break_on_hyphens=False,
            )
        ) or (text,)
        if len(lines) > _MAX_LINES:
            continue
        points = _fitted_points(max(lines, key=len), asked=asked, width=width)
        if points >= asked * _WRAP_BELOW:
            return lines, points
        if points > best[1]:
            best = (lines, points)
    return best


def _line_y(position: Position, policy: RenderPolicy, *, index: int, count: int, step: int) -> str:
    """Where line ``index`` of ``count`` sits, keeping the block in the safe band."""
    if position is Position.TOP:
        return f"h*{policy.output.safe_top_ratio}+{index * step}"
    if position is Position.CENTER:
        return f"(h-{count * step})/2+{index * step}"
    return f"h-h*{policy.output.safe_bottom_ratio}-{(count - index) * step}"


def _fitted_points(text: str, *, asked: int, width: int) -> int:
    """The template's font size, or the largest one this string fits at.

    ``drawtext`` draws one unwrapped line and clips whatever runs off the frame,
    silently and at both ends because the line is centred. A template asking for
    3.8% of a 1920 height gets 73 points, and "Get 20% off use Code: 07968189"
    at 73 points is 1,300 pixels wide on a 1,080-wide clip: the first real
    render lost "Ge" from the front and "89" from the back of a discount code
    the brief requires. A code missing two digits is worse than no code, because
    it looks usable.

    Shrinking rather than refusing: refusing a render over a font size would
    park a clip for something the renderer can simply do. A code, a handle or a
    disclosure shrinks and keeps its one line; only text that would shrink past
    readability is wrapped, by :func:`_wrapped`, at spaces.

    ``_AVERAGE_ADVANCE`` is **measured, not assumed**, and that is the whole
    reason this function needed a second attempt: the half-the-point-size figure
    :func:`_characters_per_line` uses is the textbook one for regular Latin
    text, the first version of this borrowed it, and the code was still clipped
    - short by exactly the difference between a regular face and the bold one a
    caption is set in.
    """
    usable = Decimal(width) * _USABLE_WIDTH
    span = max(Decimal("1"), Decimal(len(text)) * _AVERAGE_ADVANCE)
    return max(8, min(asked, int(usable / span)))


def _characters_per_line(*, width: int, side_margin: int, size: int, ceiling: int) -> int:
    """How many characters fit across the frame at this font size.

    A heuristic, and stated as one: a proportional font has no character width,
    and half the point size is the usual stand-in for the average advance of
    Latin text. It is the smaller of this and what the template asked for,
    because a template's number is written without knowing the frame - 42
    characters is reasonable at 720p and overflows a 1080-wide clip at 4.5% of
    a 1920 height, which is exactly what the first real render did.
    """
    usable = max(1, width - 2 * side_margin)
    fits = int(usable / max(1, size * 0.5))
    return max(8, min(ceiling, fits))


def _ass_text(text: str) -> str:
    """Transcript text with the format's own syntax neutralised."""
    return text.replace("{", "(").replace("}", ")").replace("\n", " ")


def _wrap(text: str, width: int) -> list[str]:
    """Greedy wrap into lines of at most ``width`` characters. Nothing is lost.

    It used to stop at the template's line limit and **drop the rest of the
    sentence**, on the argument that a caption overflowing its box covers the
    speaker's face. The argument was about the box and the cost was paid by the
    words: at 26 characters over two lines a cue holds about 52, a transcript
    segment is routinely three times that, and the operator's description of
    the result was that it hears one sentence and leaves the other. The line
    limit is a limit on what is on screen *at once*, which is
    :func:`_pages`'s job, not a limit on what is said.
    """
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if len(candidate) <= width or not current:
            current = candidate
            continue
        lines.append(current)
        current = word
    if current:
        lines.append(current)
    return lines or [text]


def _pages(
    lines: list[str], max_lines: int, *, start: Decimal, end: Decimal
) -> list[tuple[Decimal, Decimal, list[str]]]:
    """One cue's lines as successive screens, sharing the cue's own window.

    A segment too long for one screen becomes several that play in sequence
    inside the time the words were actually spoken - so every word appears, and
    none of them appears while something else is being said.

    The window is split **by character count, not evenly**. Speech is roughly
    uniform in characters per second, so a page carrying twice the text earns
    twice the time; equal shares would leave a full screen up for the same
    moment as a three-word one. Boundaries are accumulated as exact fractions of
    the whole so the last page ends precisely at ``end`` rather than at the sum
    of five roundings.
    """
    if not lines:
        return []

    pages = [lines[index : index + max_lines] for index in range(0, len(lines), max_lines)]
    if len(pages) == 1:
        return [(start, end, pages[0])]

    weights = [max(1, sum(len(line) for line in page)) for page in pages]
    total = sum(weights)
    span = end - start

    timed: list[tuple[Decimal, Decimal, list[str]]] = []
    consumed = 0
    cursor = start
    for page, weight in zip(pages, weights, strict=True):
        consumed += weight
        boundary = end if consumed == total else start + span * Decimal(consumed) / Decimal(total)
        timed.append((cursor, boundary, page))
        cursor = boundary
    return timed


def _ass_time(seconds: Decimal) -> str:
    """``h:mm:ss.cc`` - centiseconds, which is all the format carries."""
    total = int(seconds)
    centis = int((seconds - total) * 100)
    return f"{total // 3600:d}:{total // 60 % 60:02d}:{total % 60:02d}.{centis:02d}"


def _font_points(ratio: Decimal, height: int) -> int:
    """A ratio of the frame height as the integer FFmpeg wants."""
    return max(1, int(ratio * Decimal(height)))


def _ffmpeg_colour(value: str) -> str:
    """``#RRGGBB`` as FFmpeg's ``0xRRGGBB``."""
    return "0x" + value.lstrip("#")


def _contrast_colour(value: str) -> str:
    """Black behind light text, white behind dark text.

    Derived from the text's own luminance rather than asked of the template,
    because the thing an outline has to contrast with is not the text - it is
    whatever the footage is doing behind it, which nothing knows in advance.
    Outlining light text in black and dark text in white is legible over both,
    which is the property that matters.

    Rec. 601 coefficients: the point is which side of mid-grey the colour sits
    on, and any of the standard weightings answers that the same way.
    """
    rgb = value.lstrip("#")
    red, green, blue = (int(rgb[index : index + 2], 16) for index in (0, 2, 4))
    luminance = 0.299 * red + 0.587 * green + 0.114 * blue
    return "black" if luminance > 127 else "white"


def _ass_colour(value: str) -> str:
    """``#RRGGBB`` as libass's ``&HAABBGGRR`` - opaque, and byte-reversed."""
    rgb = value.lstrip("#")
    return f"&H00{rgb[4:6]}{rgb[2:4]}{rgb[0:2]}"


# =============================================================================
# Reading the plan and ffprobe's answer
# =============================================================================


def _only_trim(plan: RenderPlan) -> Trim:
    for op in plan.ops:
        if isinstance(op, Trim):
            return op
    raise ProviderError(
        "The plan has no trim, so there is no span to render",
        renderer=RENDERER_ID,
    )


def _single_tiles(plan: RenderPlan) -> TileBand | None:
    """The tile band of a one-cut plan."""
    return plan.cuts[0].tiles if plan.cuts else None


def _single_path(plan: RenderPlan) -> tuple[FramePoint, ...]:
    """The crop path of a one-cut plan.

    A plan always has cuts - both shapes carry them, the trim being the single
    one - so this is a lookup rather than a search. It is a function so that the
    two places needing it cannot disagree about which cut "the" cut is.
    """
    return plan.cuts[0].crop_path if plan.cuts else ()


def _single_zoom(plan: RenderPlan) -> tuple[ZoomPoint, ...]:
    """The zoom path of a one-cut plan, for the reason :func:`_single_path` exists."""
    return plan.cuts[0].zoom_path if plan.cuts else ()


def _first_overlay(plan: RenderPlan) -> Overlay | None:
    return next((op for op in plan.ops if isinstance(op, Overlay)), None)


def _first_normalise(plan: RenderPlan) -> NormaliseAudio | None:
    return next((op for op in plan.ops if isinstance(op, NormaliseAudio)), None)


def _loudnorm(target_lufs: object, sample_rate_hz: int) -> str:
    """The loudness pass, and the re-stamp it needs to leave valid audio.

    loudnorm hands on frames whose timestamps step by a single sample, and the
    muxer writes them as they are: two Momma Dee clips (2026-11-14) declared
    6.6s and 8.2s of sound over 22s and 30s of picture, 821 of 1420 packets one
    sample apart, and players stuttered. Resampling and numbering the samples
    again right after it gives every packet its real place; reproduced on the
    source, 120 irregular steps in 525 packets fell to 2.

    ``aformat`` pins what ``aresample`` hands on. Without it the image's FFmpeg
    5.1 could not choose a channel layout between ``aresample`` and
    ``asetpts`` when the watermark's input re-initialised the graph, and the
    whole render was refused.
    """
    return (
        f"loudnorm=I={target_lufs}:TP=-1.5:LRA=11,"
        f"aresample={sample_rate_hz},"
        f"aformat=sample_fmts=fltp:sample_rates={sample_rate_hz}:channel_layouts=stereo,"
        "asetpts=N/SR/TB"
    )


def _encoder(codec: str, table: dict[str, str], kind: str) -> str:
    try:
        return table[codec]
    except KeyError as exc:  # pragma: no cover - the loader allows only these
        raise ProviderUnavailableError(
            f"This renderer has no {kind} encoder for {codec!r}",
            renderer=RENDERER_ID,
            known=sorted(table),
        ) from exc


def _duration_of(document: dict[str, Any], video: dict[str, Any]) -> Decimal:
    """The container's duration, falling back to the video stream's.

    Some muxers write it in one place and some in the other. A file with neither
    is a file ffprobe could not measure, and saying so beats reporting zero.
    """
    for candidate in (document.get("format", {}).get("duration"), video.get("duration")):
        if candidate is None:
            continue
        try:
            return Decimal(str(candidate)).quantize(Decimal("0.001"))
        except InvalidOperation:  # pragma: no cover - defensive
            continue
    raise ProviderError("ffprobe reported no duration for the file", renderer=RENDERER_ID)


def _frame_rate(video: dict[str, Any]) -> Decimal | None:
    """``30000/1001`` as a decimal, or ``None`` when it is not reported."""
    raw = video.get("avg_frame_rate") or video.get("r_frame_rate")
    if not raw or "/" not in str(raw):
        return None
    numerator, _, denominator = str(raw).partition("/")
    try:
        divisor = Decimal(denominator)
        if divisor == 0:
            return None
        return (Decimal(numerator) / divisor).quantize(Decimal("0.001"))
    except InvalidOperation:  # pragma: no cover - defensive
        return None


def _suffix(plan: RenderPlan) -> str:
    suffix = Path(plan.source_storage_key).suffix
    return suffix if len(suffix) <= 8 else ""


def _tail(stderr: str | None, limit: int = 800) -> str:
    """The end of FFmpeg's output, which is where the reason is."""
    if not stderr:
        return ""
    return stderr[-limit:]


def _run(
    argv: Sequence[str], timeout_s: int, cwd: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a binary with no shell, capturing both streams.

    ``cwd`` is the render workspace, and it is what lets the filtergraph name
    the caption file and the font without a path - see
    :data:`_NO_PATHS_IN_THE_GRAPH`.

    ``shell=False`` is the default and is restated in this comment rather than
    in the call, because it is the property that makes the escaping above about
    a filtergraph rather than about a command line.
    """
    try:
        return subprocess.run(  # noqa: S603 - argv is a list, never a shell string
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            cwd=cwd,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(
            "FFmpeg did not finish in time and was stopped",
            renderer=RENDERER_ID,
            timeout_s=timeout_s,
        ) from exc
    except OSError as exc:
        raise ProviderUnavailableError(
            "Could not start FFmpeg",
            renderer=RENDERER_ID,
            error=str(exc),
        ) from exc
