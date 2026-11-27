"""The FFmpeg renderer, tested without FFmpeg (SPEC 24).

The binary is not on every machine that runs this suite, and a test that needed
it would be a test nobody runs. What is covered here is everything between the
plan and the process: the argument vector, the filter chain, the caption file,
and the reading of ffprobe's answer. What is not covered is whether libx264
encodes correctly, which is not ours.

The stub runner is the whole trick. It answers as ``ffmpeg`` or as ``ffprobe``
depending on which binary was invoked, writes the output file the real one would
write, and records every argument vector - so a test can assert on the command
that *would* have run.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from cros.core.domain.enums import ContentType
from cros.core.errors import ProviderError, ProviderUnavailableError
from cros.core.policies import RenderPolicy, load_render_policy
from cros.core.ports.video import RenderRequest
from cros.core.render.models import (
    Assemble,
    BurnCaptions,
    BurnHookCard,
    CaptionCue,
    Cut,
    DrawText,
    FitMode,
    NormaliseAudio,
    Overlay,
    Position,
    Reframe,
    RenderOp,
    RenderPlan,
    Trim,
)
from cros.infrastructure.fakes import InMemoryStorage
from cros.infrastructure.video import FfmpegRenderer

pytestmark = pytest.mark.unit

SOURCE_KEY = "assets/1/source.mp4"
OUTPUT_KEY = "clips/1/clip.mp4"

PROBE_JSON = {
    "format": {"duration": "30.000"},
    "streams": [
        {
            "codec_type": "video",
            "codec_name": "h264",
            "width": 1080,
            "height": 1920,
            "avg_frame_rate": "30000/1001",
        },
        {"codec_type": "audio", "codec_name": "aac"},
    ],
}


class StubRunner:
    """Answers as whichever binary was invoked, and remembers every call."""

    def __init__(self, *, probe: dict[str, Any] | None = None, returncode: int = 0) -> None:
        self._probe = PROBE_JSON if probe is None else probe
        self._returncode = returncode
        self.calls: list[list[str]] = []
        self.workspace: Path | None = None
        #: The caption script as it was handed to FFmpeg. Captured while the
        #: workspace still exists - it is a temp directory and is gone by the
        #: time an assertion could look.
        self.captions: str | None = None
        #: The opening card's own script, captured for the same reason and from
        #: the same vanishing workspace.
        self.hook: str | None = None

    def __call__(
        self, argv: list[str], timeout_s: int, cwd: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        if cwd is not None:
            # Whatever the filtergraph named without a path has to be here, or
            # the real FFmpeg would not find it either.
            self.workspace = Path(cwd)
            script = self.workspace / "captions.ass"
            if script.exists():
                self.captions = script.read_text(encoding="utf-8")
            card = self.workspace / "hook.ass"
            if card.exists():
                self.hook = card.read_text(encoding="utf-8")
        if "-show_streams" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self._probe), stderr="")
        if self._returncode == 0:
            # The real one writes the file; a renderer that did not check would
            # otherwise pass this suite and fail on the first real render.
            Path(argv[-1]).write_bytes(b"\x00\x00\x00 ftypisom" + b"encoded" * 512)
        return subprocess.CompletedProcess(
            argv, self._returncode, stdout="", stderr="x264 [error]: something\n"
        )

    @property
    def render_argv(self) -> list[str]:
        return next(argv for argv in self.calls if "-show_streams" not in argv)

    def chain(self, flag: str = "-vf") -> str:
        argv = self.render_argv
        return argv[argv.index(flag) + 1]


@pytest.fixture(scope="module")
def policy() -> RenderPolicy:
    return load_render_policy()


#: The binary check only asks whether the path exists, and this one does on
#: every machine that can run the suite. The stub answers instead of running it.
_EXISTING_BINARY = sys.executable


@pytest.fixture
def storage() -> InMemoryStorage:
    store = InMemoryStorage()
    store.put(SOURCE_KEY, io.BytesIO(b"source bytes" * 100), content_type="video/mp4")
    store.put("brand/mark.png", io.BytesIO(b"\x89PNG" + b"mark"), content_type="image/png")
    return store


def _plan(*ops: RenderOp, fps: int | None = None) -> RenderPlan:
    operations: tuple[RenderOp, ...] = ops or (
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        Reframe(width=1080, height=1920, fit=FitMode.CROP, background="#000000"),
    )
    return RenderPlan(
        cuts=(
            Cut(
                source_storage_key=SOURCE_KEY,
                start_s=Decimal("10.000"),
                end_s=Decimal("40.000"),
            ),
        ),
        content_type=ContentType.CREATIVE_CLIP,
        width=1080,
        height=1920,
        fps=fps,
        ops=operations,
        template_name="vertical",
        template_version=1,
        renderer_version="ffmpeg-1.0",
    )


def _renderer(
    storage: InMemoryStorage,
    policy: RenderPolicy,
    runner: StubRunner,
    **kwargs: Any,
) -> FfmpegRenderer:
    return FfmpegRenderer(
        storage=storage,
        policy=policy,
        ffmpeg_path=_EXISTING_BINARY,
        ffprobe_path=_EXISTING_BINARY,
        runner=runner,
        **kwargs,
    )


def _render(
    storage: InMemoryStorage,
    policy: RenderPolicy,
    runner: StubRunner,
    *,
    plan: RenderPlan | None = None,
    captions: tuple[CaptionCue, ...] = (),
    **kwargs: Any,
) -> Any:
    renderer = _renderer(storage, policy, runner, **kwargs)
    return renderer.render(
        RenderRequest(plan=plan or _plan(), output_key=OUTPUT_KEY, captions=captions)
    )


# =============================================================================
# The command
# =============================================================================


def test_the_span_is_seeked_before_the_input(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """``-ss`` before ``-i`` is the fast seek, and it resets the output's
    timestamps to zero - which is what makes the caption times line up."""
    runner = StubRunner()

    _render(storage, policy, runner)

    argv = runner.render_argv
    assert argv[argv.index("-ss") + 1] == "10.000"
    assert argv[argv.index("-t") + 1] == "30.000"
    assert argv.index("-ss") < argv.index("-i")


def test_the_encode_settings_come_from_the_policy(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    runner = StubRunner()

    _render(storage, policy, runner)

    argv = runner.render_argv
    assert argv[argv.index("-c:v") + 1] == "libx264"
    assert argv[argv.index("-crf") + 1] == str(policy.encode.crf)
    assert argv[argv.index("-pix_fmt") + 1] == policy.encode.pixel_format
    assert argv[argv.index("-ar") + 1] == str(policy.encode.audio_sample_rate_hz)


def test_renders_are_bit_exact_so_the_same_plan_gives_the_same_bytes(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """Without this the muxer writes an encoding date, and two identical renders
    differ - which would make a checksum useless for spotting a re-render."""
    runner = StubRunner()

    _render(storage, policy, runner)

    assert "+bitexact" in runner.render_argv


def test_a_forced_frame_rate_reaches_the_command(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    runner = StubRunner()

    _render(storage, policy, runner, plan=_plan(fps=30))

    argv = runner.render_argv
    assert argv[argv.index("-r") + 1] == "30"


# =============================================================================
# The filter chain
# =============================================================================


def test_a_crop_scales_up_then_crops(storage: InMemoryStorage, policy: RenderPolicy) -> None:
    runner = StubRunner()

    _render(storage, policy, runner)

    chain = runner.chain()
    assert "force_original_aspect_ratio=increase" in chain
    assert "crop=1080:1920" in chain


def test_a_pad_scales_down_then_pads_in_the_templates_colour(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    runner = StubRunner()
    plan = _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        Reframe(width=1080, height=1920, fit=FitMode.PAD, background="#101820"),
    )

    _render(storage, policy, runner, plan=plan)

    chain = runner.chain()
    assert "force_original_aspect_ratio=decrease" in chain
    assert "color=0x101820" in chain


def test_the_chain_follows_the_plans_order(storage: InMemoryStorage, policy: RenderPolicy) -> None:
    """A watermark sized against the output frame has to come after the reframe,
    and the plan already says so - this module does not re-decide it."""
    runner = StubRunner()
    plan = _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        Reframe(width=1080, height=1920, fit=FitMode.CROP, background="#000000"),
        BurnCaptions(
            position=Position.BOTTOM,
            font_size_ratio=Decimal("0.045"),
            max_chars_per_line=42,
            max_lines=2,
            box_colour="#000000",
            text_colour="#FFFFFF",
        ),
    )

    _render(
        storage,
        policy,
        runner,
        plan=plan,
        captions=(CaptionCue(Decimal("10.0"), Decimal("12.0"), "Hello."),),
    )

    chain = runner.chain()
    assert chain.index("scale=") < chain.index("ass=")


def test_audio_normalisation_uses_the_policy_target(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    runner = StubRunner()
    plan = _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        NormaliseAudio(target_lufs=policy.encode.loudness_target_lufs),
    )

    _render(storage, policy, runner, plan=plan)

    assert f"loudnorm=I={policy.encode.loudness_target_lufs}" in runner.chain("-af")
    # loudnorm hands on frames whose timestamps step by one sample: two
    # clips shipped declaring 6.6s and 8.2s of sound over 22s and 30s of
    # picture, and players stuttered. Resampled and re-stamped right after it.
    assert runner.chain("-af").endswith(
        f",aresample={policy.encode.audio_sample_rate_hz},"
        f"aformat=sample_fmts=fltp:sample_rates={policy.encode.audio_sample_rate_hz}"
        ":channel_layouts=stereo,asetpts=N/SR/TB"
    )


def test_a_watermark_becomes_a_second_input_and_an_overlay(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    runner = StubRunner()
    plan = _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        Reframe(width=1080, height=1920, fit=FitMode.CROP, background="#000000"),
        Overlay(
            storage_key="brand/mark.png",
            position=Position.TOP,
            scale_ratio=Decimal("0.180"),
            opacity=Decimal("0.850"),
        ),
    )

    _render(storage, policy, runner, plan=plan)

    argv = runner.render_argv
    assert argv.count("-i") == 2
    graph = runner.chain("-filter_complex")
    assert "overlay=" in graph and "colorchannelmixer=aa=0.850" in graph
    assert argv[argv.index("-map") + 1] == "[out]"


# =============================================================================
# The assembly
# =============================================================================

#: The second file an edit draws on. Two sources and three cuts is the smallest
#: shape that has the property this section is about: one file used twice.
OTHER_KEY = "assets/2/source.mp4"

#: The cuts of clip ``01a04540``, which rendered at 70.167s against a plan of
#: 39.660s and parked at ``QC_FAILED``. Two of them come out of one file and
#: the later span is listed *first*, which is what an edit chosen by a model
#: normally looks like - it orders by what to say, not by where it is.
_CUTS = (
    (SOURCE_KEY, "161.580", "168.080"),
    (OTHER_KEY, "96.430", "102.590"),
    (SOURCE_KEY, "123.580", "137.580"),
)


def _assembled_plan(*extra: RenderOp) -> RenderPlan:
    cuts = tuple(
        Cut(source_storage_key=key, start_s=Decimal(start), end_s=Decimal(end))
        for key, start, end in _CUTS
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
            *extra,
        ),
        template_name="edit",
        template_version=1,
        renderer_version="ffmpeg-1.0",
    )


@pytest.fixture
def two_sources(storage: InMemoryStorage) -> InMemoryStorage:
    storage.put(OTHER_KEY, io.BytesIO(b"other bytes" * 100), content_type="video/mp4")
    return storage


def test_every_cut_is_its_own_input_even_when_two_come_from_one_file(
    two_sources: InMemoryStorage, policy: RenderPolicy
) -> None:
    """Three cuts, three ``-i``, and the file used twice is opened twice.

    Not a saving worth making: **two ``trim`` filters fed from one input do not
    both hold their end.** Measured on the container's FFmpeg 5.1 - the host's
    9.0 gets it right, which is why the suite never saw it - a graph cutting
    ``161.580-168.080`` and ``123.580-137.580`` out of a single input rendered
    the second piece as 44.500s: its own start, and the *other* branch's end.
    An explicit ``split`` does not help either. Separate inputs do.
    """
    runner = StubRunner()

    _render(two_sources, policy, runner, plan=_assembled_plan())

    argv = runner.render_argv
    assert argv.count("-i") == 3
    spans = [
        (argv[index - 3], argv[index - 1])
        for index, value in enumerate(argv)
        if value == "-i" and argv[index - 4] == "-ss"
    ]
    assert spans == [("161.580", "6.500"), ("96.430", "6.160"), ("123.580", "14.000")]
    inputs = [argv[index + 1] for index, value in enumerate(argv) if value == "-i"]
    assert inputs[0] == inputs[2], "the file used by two cuts is staged once and opened twice"


def test_the_assembled_graph_does_no_cutting_of_its_own(
    two_sources: InMemoryStorage, policy: RenderPolicy
) -> None:
    """The span is taken on the input, so ``trim`` appears nowhere.

    This is the invariant, not an implementation detail: a ``trim`` back in the
    graph is the defect above, and it is silent - the clip renders, and only
    the duration says anything.
    """
    runner = StubRunner()

    _render(two_sources, policy, runner, plan=_assembled_plan())

    graph = runner.chain("-filter_complex")
    assert "trim=" not in graph and "atrim=" not in graph


def test_the_pieces_are_paced_and_reframed_before_they_are_joined(
    two_sources: InMemoryStorage, policy: RenderPolicy
) -> None:
    """``concat`` refuses streams that disagree, so every piece is brought to
    the output frame first - and the join names as many pieces as there are."""
    runner = StubRunner()

    _render(two_sources, policy, runner, plan=_assembled_plan())

    graph = runner.chain("-filter_complex")
    assert graph.count("fps=30") == 3
    assert graph.count("format=yuv420p,setsar=1") == 3
    assert "concat=n=3:v=1:a=1" in graph
    assert graph.index("fps=30") < graph.index("concat=")


def test_an_assembly_normalises_its_audio_inside_the_graph(
    two_sources: InMemoryStorage, policy: RenderPolicy
) -> None:
    """FFmpeg refuses simple and complex filtering on one stream, so the
    loudness pass cannot be the single-cut path's ``-af``."""
    runner = StubRunner()
    plan = _assembled_plan(NormaliseAudio(target_lufs=Decimal("-14.0")))

    _render(two_sources, policy, runner, plan=plan)

    argv = runner.render_argv
    assert "-af" not in argv
    assert "loudnorm=I=-14.0" in runner.chain("-filter_complex")
    assert (
        f"LRA=11,aresample={policy.encode.audio_sample_rate_hz},aformat=sample_fmts=fltp:"
        f"sample_rates={policy.encode.audio_sample_rate_hz}:channel_layouts=stereo,"
        "asetpts=N/SR/TB[anorm]" in runner.chain("-filter_complex")
    )


# =============================================================================
# Captions
# =============================================================================


def _draw_text_plan(*, colour: str = "#FFFFFF") -> RenderPlan:
    return _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        DrawText(
            text="Get 20% off use Code: 07968189",
            position=Position.TOP,
            font_size_ratio=Decimal("0.038"),
            text_colour=colour,
        ),
    )


def _captions_plan(ratio: str = "0.045") -> RenderPlan:
    return _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        BurnCaptions(
            position=Position.BOTTOM,
            font_size_ratio=Decimal(ratio),
            max_chars_per_line=42,
            max_lines=2,
            box_colour="#000000",
            text_colour="#FFFFFF",
        ),
    )


def test_caption_times_are_rebased_onto_the_clip(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """The transcript's times are the source's. A caption file with source
    timestamps puts every line on screen minutes after the words were said."""
    runner = StubRunner()

    _render(
        storage,
        policy,
        runner,
        plan=_captions_plan(),
        captions=(
            CaptionCue(Decimal("10.500"), Decimal("13.000"), "Most people think focus."),
            CaptionCue(Decimal("13.000"), Decimal("16.000"), "It is not about willpower."),
        ),
    )

    assert runner.captions is not None
    assert "Dialogue: 0,0:00:00.50,0:00:03.00," in runner.captions
    assert "Dialogue: 0,0:00:03.00,0:00:06.00," in runner.captions


@pytest.mark.parametrize(
    ("colour", "outline"),
    [("#FFFFFF", "black"), ("#000000", "white"), ("#F2C744", "black"), ("#1A2E5A", "white")],
)
def test_burned_text_is_outlined_against_whatever_is_behind_it(
    storage: InMemoryStorage,
    policy: RenderPolicy,
    tmp_path: Path,
    colour: str,
    outline: str,
) -> None:
    """A template names the text's colour and cannot name the footage's.

    White on the blurred white of a screen recording put a required discount
    code in the file, at the right size, in the safe band, and invisible.
    """
    font = tmp_path / "font.ttf"
    font.write_bytes(b"not really a font")
    runner = StubRunner()

    _render(
        storage,
        policy,
        runner,
        plan=_draw_text_plan(colour=colour),
        font_path=str(font),
    )

    chain = runner.chain()
    assert f"bordercolor={outline}" in chain
    assert "borderw=" in chain


def test_a_zoomed_fill_draws_the_picture_wider_and_crops_it_back(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """Fitting can only fill the frame's narrower dimension, so a 16:9 source
    is 32% of a 9:16 frame however the filter is written. Drawing it wider and
    cropping is the only thing that makes the picture bigger."""
    runner = StubRunner()
    plan = _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        Reframe(
            width=1080,
            height=1920,
            fit=FitMode.BLUR,
            background="#000000",
            zoom=Decimal("1.8"),
        ),
    )

    _render(storage, policy, runner, plan=plan)

    graph = runner.chain("-filter_complex")
    assert "scale=1944:-2" in graph  # 1080 * 1.8, rounded down to even
    assert "crop='min(iw,1080)':'min(ih,1920)'" in graph


def test_an_unzoomed_fill_still_draws_the_whole_source(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    runner = StubRunner()
    plan = _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        Reframe(width=1080, height=1920, fit=FitMode.BLUR, background="#000000"),
    )

    _render(storage, policy, runner, plan=plan)

    assert "scale=1080:-2" in runner.chain("-filter_complex")


def test_an_overlay_too_wide_for_the_frame_is_shrunk_not_clipped(
    storage: InMemoryStorage, policy: RenderPolicy, tmp_path: Path
) -> None:
    """drawtext draws one unwrapped centred line and clips both ends of it.

    The first real render lost "Ge" from the front and "89" from the back of a
    discount code the brief requires, which is worse than no code: it looks
    usable.
    """
    font = tmp_path / "font.ttf"
    font.write_bytes(b"not really a font")
    runner = StubRunner()
    plan = _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        DrawText(
            text="Get 20% off use Code: 07968189",
            position=Position.TOP,
            # 3.8% of 1920 is 72 points; 30 characters at 72 is far wider than
            # the 1080 the clip is.
            font_size_ratio=Decimal("0.038"),
            text_colour="#FFFFFF",
        ),
    )

    _render(storage, policy, runner, plan=plan, font_path=str(font))

    chain = runner.chain()
    assert "fontsize=72:" not in chain
    assert "fontsize=51:" in chain  # 1080 * 0.92 / (30 * 0.64), the measured advance


def test_an_overlay_that_already_fits_keeps_the_size_it_asked_for(
    storage: InMemoryStorage, policy: RenderPolicy, tmp_path: Path
) -> None:
    """Shrinking is a ceiling, not a policy: a short overlay is unaffected."""
    font = tmp_path / "font.ttf"
    font.write_bytes(b"not really a font")
    runner = StubRunner()
    plan = _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        DrawText(
            text="#ad",
            position=Position.TOP,
            font_size_ratio=Decimal("0.038"),
            text_colour="#FFFFFF",
        ),
    )

    _render(storage, policy, runner, plan=plan, font_path=str(font))

    assert "fontsize=72:" in runner.chain()


def test_a_long_segment_keeps_every_word_across_several_screens(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """It used to keep two lines and throw the rest of the sentence away.

    At 26 characters over two lines a cue holds about 52; a transcript segment
    is routinely three times that, so the clip heard one half of every sentence
    and burned nothing of the other.
    """
    said = (
        "The maximum daily drawdown is three percent while the maximum overall "
        "drawdown is six percent and they do not use the same calculation basis"
    )
    runner = StubRunner()

    _render(
        storage,
        policy,
        runner,
        plan=_plan(
            Trim(start_s=Decimal("0"), end_s=Decimal("30.000")),
            BurnCaptions(
                position=Position.BOTTOM,
                font_size_ratio=Decimal("0.062"),
                max_chars_per_line=26,
                max_lines=2,
                box_colour="#000000",
                text_colour="#FFFFFF",
            ),
        ),
        captions=(CaptionCue(Decimal("0"), Decimal("9.000"), said),),
    )

    assert runner.captions is not None
    burned = " ".join(
        line.split(",,0,0,0,,")[1].replace("\\N", " ")
        for line in runner.captions.splitlines()
        if line.startswith("Dialogue:")
    )
    for word in said.split():
        assert word in burned


def test_the_screens_share_the_window_the_words_were_spoken_in(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """Sequential inside the cue, not overlapping and not spilling past it: a
    caption still on screen while the next sentence plays is the defect the old
    dropping behaviour was avoiding, and it is avoided here too."""
    runner = StubRunner()

    _render(
        storage,
        policy,
        runner,
        plan=_plan(
            Trim(start_s=Decimal("0"), end_s=Decimal("30.000")),
            BurnCaptions(
                position=Position.BOTTOM,
                font_size_ratio=Decimal("0.062"),
                max_chars_per_line=26,
                max_lines=2,
                box_colour="#000000",
                text_colour="#FFFFFF",
            ),
        ),
        captions=(CaptionCue(Decimal("0"), Decimal("8.000"), "one two three four five " * 6),),
    )

    assert runner.captions is not None
    dialogue = [line for line in runner.captions.splitlines() if line.startswith("Dialogue:")]
    assert len(dialogue) > 1
    assert dialogue[0].startswith("Dialogue: 0,0:00:00.00,")
    assert ",0:00:08.00," in dialogue[-1]


def test_captions_sit_above_the_platforms_own_interface(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """The same band ``drawtext`` was moved out of, and libass was not.

    A sixteenth of the frame put the burned line underneath TikTok's caption
    stack: present in the file, correct, and unread. 0.22 of 1920 is 422.
    """
    runner = StubRunner()

    _render(
        storage,
        policy,
        runner,
        plan=_captions_plan(),
        captions=(CaptionCue(Decimal("10.0"), Decimal("12.0"), "Hello."),),
    )

    assert runner.captions is not None
    margin = int(1920 * policy.output.safe_bottom_ratio)
    assert f",{margin},1" in runner.captions
    assert margin > 1920 // 16


def test_the_caption_font_is_a_fraction_of_the_frame_height(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """So a template renders the same at 1080x1920 and at 720x1280."""
    runner = StubRunner()

    _render(
        storage,
        policy,
        runner,
        plan=_captions_plan("0.050"),
        captions=(CaptionCue(Decimal("10.0"), Decimal("12.0"), "Hello."),),
    )

    assert runner.captions is not None
    assert "Style: Default,Arial,96," in runner.captions  # 0.050 * 1920


def test_the_caption_script_declares_the_frame_it_was_written_for(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """libass scales the font against the script's own resolution, and defaults
    to 288 when nothing declares one - which turned 4.5% of the height into 30%
    of it on the first real render."""
    runner = StubRunner()

    _render(
        storage,
        policy,
        runner,
        plan=_captions_plan(),
        captions=(CaptionCue(Decimal("10.0"), Decimal("12.0"), "Hello."),),
    )

    assert runner.captions is not None
    assert "PlayResX: 1080" in runner.captions
    assert "PlayResY: 1920" in runner.captions


def test_a_long_caption_is_wrapped_to_what_fits_the_frame(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """The template's 42 characters is written without knowing the frame. At
    4.5% of a 1920 height in a 1080-wide clip it overflows, so the renderer
    takes the smaller of the two."""
    runner = StubRunner()

    _render(
        storage,
        policy,
        runner,
        plan=_captions_plan(),
        captions=(
            CaptionCue(
                Decimal("10.0"),
                Decimal("14.0"),
                "Most people think focus is about willpower but it is not",
            ),
        ),
    )

    assert runner.captions is not None
    dialogue = runner.captions.rsplit(",,", 1)[-1].strip()
    assert "\\N" in dialogue, "it was wrapped"
    assert all(len(line) <= 42 for line in dialogue.split("\\N"))


def test_braces_in_a_transcript_cannot_become_style_overrides(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """``{...}`` is an override block in this format: text from a transcript
    could otherwise reposition, recolour or hide itself."""
    runner = StubRunner()

    _render(
        storage,
        policy,
        runner,
        plan=_captions_plan(),
        captions=(CaptionCue(Decimal("10.0"), Decimal("12.0"), "{\\an8}hidden"),),
    )

    assert runner.captions is not None
    dialogue = runner.captions.rsplit(",,", 1)[-1]
    assert "{" not in dialogue and "}" not in dialogue


def test_burning_captions_with_no_cues_is_refused(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    runner = StubRunner()
    plan = _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        BurnCaptions(
            position=Position.BOTTOM,
            font_size_ratio=Decimal("0.045"),
            max_chars_per_line=42,
            max_lines=2,
            box_colour="#000000",
            text_colour="#FFFFFF",
        ),
    )

    with pytest.raises(ProviderError, match="no cues"):
        _render(storage, policy, runner, plan=plan)


# =============================================================================
# Fixed text
# =============================================================================


def test_fixed_text_without_a_font_is_refused_rather_than_dropped(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """A missing overlay is exactly what QC cannot see, so it must not be a
    silent outcome."""
    runner = StubRunner()
    plan = _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        DrawText(
            text="#ad",
            position=Position.TOP,
            font_size_ratio=Decimal("0.035"),
            text_colour="#FFFFFF",
        ),
    )

    with pytest.raises(ProviderUnavailableError, match="font"):
        _render(storage, policy, runner, plan=plan)


def test_fixed_text_with_a_font_reaches_drawtext(
    storage: InMemoryStorage, policy: RenderPolicy, tmp_path: Path
) -> None:
    font = tmp_path / "font.ttf"
    font.write_bytes(b"not really a font")
    runner = StubRunner()
    plan = _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        DrawText(
            text="Paid partnership",
            position=Position.TOP,
            font_size_ratio=Decimal("0.035"),
            text_colour="#FFCC00",
        ),
    )

    _render(storage, policy, runner, plan=plan, font_path=str(font))

    chain = runner.chain()
    assert "drawtext=" in chain
    assert "fontcolor=0xFFCC00" in chain
    assert "textfile=text-" in chain
    # Named without a path: the font is copied into the workspace FFmpeg runs
    # in, because a path in a filtergraph is unescaped more than once.
    assert "fontfile=font.ttf" in chain


# =============================================================================
# Results and failures
# =============================================================================


def test_the_clip_is_stored_and_measured(storage: InMemoryStorage, policy: RenderPolicy) -> None:
    """What comes back is ffprobe's reading of the file, not the plan repeated:
    otherwise QC would be comparing a number with itself."""
    runner = StubRunner()

    call = _render(storage, policy, runner)

    assert storage.exists(OUTPUT_KEY)
    assert call.result.storage_key == OUTPUT_KEY
    assert call.result.probe.width == 1080
    assert call.result.probe.duration_s == Decimal("30.000")
    assert call.result.probe.fps == Decimal("29.970")
    assert call.result.probe.has_audio is True
    assert call.result.checksum_sha256


def test_the_render_is_accounted_for_at_zero(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    call = _render(storage, policy, StubRunner())

    assert call.usage.cost.is_zero
    assert call.usage.units["clip_seconds"] == Decimal("30.000")


def test_a_failing_ffmpeg_reports_the_end_of_its_own_output(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """Which is where FFmpeg puts the reason."""
    with pytest.raises(ProviderError, match="refused"):
        _render(storage, policy, StubRunner(returncode=1))


def test_a_missing_binary_is_unavailability_not_a_failed_clip(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    renderer = FfmpegRenderer(
        storage=storage,
        policy=policy,
        ffmpeg_path="ffmpeg-that-is-not-installed",
        runner=StubRunner(),
    )

    with pytest.raises(ProviderUnavailableError, match="not on this machine"):
        renderer.render(RenderRequest(plan=_plan(), output_key=OUTPUT_KEY))


def test_a_file_with_no_video_stream_is_refused(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    runner = StubRunner(
        probe={"format": {"duration": "30.0"}, "streams": [{"codec_type": "audio"}]}
    )

    with pytest.raises(ProviderError, match="no video stream"):
        _render(storage, policy, runner)


def test_a_probe_without_a_duration_is_refused_rather_than_reported_as_zero(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    runner = StubRunner(
        probe={
            "format": {},
            "streams": [
                {"codec_type": "video", "codec_name": "h264", "width": 1080, "height": 1920}
            ],
        }
    )

    with pytest.raises(ProviderError, match="no duration"):
        _render(storage, policy, runner)


def test_an_unreported_frame_rate_is_none_not_zero(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    runner = StubRunner(
        probe={
            "format": {"duration": "30.0"},
            "streams": [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1080,
                    "height": 1920,
                    "avg_frame_rate": "0/0",
                }
            ],
        }
    )

    call = _render(storage, policy, runner)

    assert call.result.probe.fps is None
    assert call.result.probe.has_audio is False


# =============================================================================
# The opening card
#
# It reuses the caption path rather than the overlay path, and that is the thing
# worth testing: a hook is a sentence, so it needs wrapping, a box and an end,
# and ``drawtext`` has none of the three.
# =============================================================================

HOOK = "$9,650 in four days"


def _hook_plan(*extra: RenderOp) -> RenderPlan:
    return _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        Reframe(width=1080, height=1920, fit=FitMode.CROP, background="#000000"),
        BurnHookCard(
            text=HOOK,
            end_s=Decimal("2.250"),
            position=Position.CENTER,
            font_size_ratio=Decimal("0.075"),
            box_colour="#000000",
            text_colour="#FFFFFF",
        ),
        *extra,
    )


def test_the_card_is_its_own_subtitle_file(storage: InMemoryStorage, policy: RenderPolicy) -> None:
    """A second file rather than a second style in the caption script, because
    the two are independently present: footage that carries its own burned
    subtitles has the captions dropped from the plan and still gets a hook."""
    runner = StubRunner()

    _render(storage, policy, runner, plan=_hook_plan())

    assert "ass=hook.ass" in runner.chain()
    assert runner.hook is not None
    assert HOOK in runner.hook


def test_the_card_opens_the_clip_and_leaves(storage: InMemoryStorage, policy: RenderPolicy) -> None:
    """From zero, because the plan's ``end_s`` is on the finished clip's clock -
    and to exactly where the plan says, because a card that never leaves is a
    watermark."""
    runner = StubRunner()

    _render(storage, policy, runner, plan=_hook_plan())

    assert runner.hook is not None
    assert "Dialogue: 0,0:00:00.00,0:00:02.25," in runner.hook


def test_the_cards_clock_is_not_the_trims(storage: InMemoryStorage, policy: RenderPolicy) -> None:
    """The one arithmetic slip available here. A trim's captions are rebased by
    its start; the card was never on a source's clock, so subtracting the same
    start would push it ten seconds into a clip it is supposed to open."""
    runner = StubRunner()

    _render(storage, policy, runner, plan=_hook_plan())

    assert runner.hook is not None
    assert "0:00:10." not in runner.hook


def test_a_card_and_captions_are_both_burned(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """Two ``ass`` filters in one chain, each with its own file and its own
    style. The template keeps them in different bands, so they do not overlap."""
    runner = StubRunner()

    plan = _hook_plan(
        BurnCaptions(
            position=Position.BOTTOM,
            font_size_ratio=Decimal("0.045"),
            max_chars_per_line=42,
            max_lines=2,
            box_colour="#000000",
            text_colour="#FFFFFF",
        )
    )
    _render(
        storage,
        policy,
        runner,
        plan=plan,
        captions=(CaptionCue(Decimal("10.500"), Decimal("13.000"), "Most people think focus."),),
    )

    chain = runner.chain()
    assert "ass=hook.ass" in chain
    assert "ass=captions.ass" in chain
    assert runner.hook is not None and runner.captions is not None
    assert HOOK in runner.hook
    assert HOOK not in runner.captions


def test_an_edit_burns_its_card_after_the_join(
    two_sources: InMemoryStorage, policy: RenderPolicy
) -> None:
    """Where the captions go, and for the same reason: before the join there is
    no clip for a card to be at the start of."""
    runner = StubRunner()

    _render(
        two_sources,
        policy,
        runner,
        plan=_assembled_plan(
            BurnHookCard(
                text=HOOK,
                end_s=Decimal("2.250"),
                position=Position.CENTER,
                font_size_ratio=Decimal("0.075"),
                box_colour="#000000",
                text_colour="#FFFFFF",
            )
        ),
    )

    graph = runner.chain("-filter_complex")
    assert "ass=hook.ass" in graph
    assert runner.hook is not None
    assert "Dialogue: 0,0:00:00.00,0:00:02.25," in runner.hook


def test_the_card_is_set_against_the_output_frame(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """libass scales its font against ``PlayResY``, which defaults to 288 when
    nothing declares one - the defect that once put three words across a whole
    frame. The card declares the frame like the captions do."""
    runner = StubRunner()

    _render(storage, policy, runner, plan=_hook_plan())

    assert runner.hook is not None
    assert "PlayResX: 1080" in runner.hook
    assert "PlayResY: 1920" in runner.hook
    # 7.5% of 1920 is 144 points, where a caption's 4.5% is 86: read at a
    # glance, not alongside the speech it belongs to.
    style = next(line for line in runner.hook.splitlines() if line.startswith("Style:"))
    assert style.split(",")[2] == "144"


def test_the_cards_braces_are_neutralised_like_any_other_burned_text(
    storage: InMemoryStorage, policy: RenderPolicy
) -> None:
    """``{...}`` is an override block in this format. The hook is written by a
    model, which makes it exactly the kind of text that must not be code."""
    runner = StubRunner()

    _render(
        storage,
        policy,
        runner,
        plan=_plan(
            Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
            BurnHookCard(
                text="{\\an8}gone",
                end_s=Decimal("2.000"),
                position=Position.CENTER,
                font_size_ratio=Decimal("0.075"),
                box_colour="#000000",
                text_colour="#FFFFFF",
            ),
        ),
    )

    assert runner.hook is not None
    assert "{" not in runner.hook.split("[Events]")[1]


def test_an_apostrophe_in_fixed_text_cannot_end_the_option(
    storage: InMemoryStorage, policy: RenderPolicy, tmp_path: Path
) -> None:
    """The brief's own "There's a whole show business mode..." ended the quoted
    value and swallowed the rest of the graph. The text goes through a file."""
    font = tmp_path / "font.ttf"
    font.write_bytes(b"not really a font")
    runner = StubRunner()
    text = "There's a whole show business mode: 100%!?"
    plan = _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        DrawText(
            text=text,
            position=Position.TOP,
            font_size_ratio=Decimal("0.035"),
            text_colour="#FFFFFF",
        ),
    )

    _render(storage, policy, runner, plan=plan, font_path=str(font))

    chain = runner.chain()
    assert "There" not in chain
    assert "textfile=text-" in chain


def test_a_sentence_too_long_for_one_readable_line_is_wrapped_at_spaces(
    storage: InMemoryStorage, policy: RenderPolicy, tmp_path: Path
) -> None:
    """Shrunk to one line it was 25 points on a 1080 frame - unreadable, and the
    brief demands readable on-screen text. Each line is centred on its own."""
    font = tmp_path / "font.ttf"
    font.write_bytes(b"not really a font")
    runner = StubRunner()
    plan = _plan(
        Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")),
        DrawText(
            text="There's a whole show business mode in STRANGER THAN HEAVEN!?",
            position=Position.TOP,
            font_size_ratio=Decimal("0.042"),
            text_colour="#FFFFFF",
        ),
    )

    _render(storage, policy, runner, plan=plan, font_path=str(font))

    chain = runner.chain()
    assert chain.count("drawtext=") >= 2
    assert "fontsize=25:" not in chain
