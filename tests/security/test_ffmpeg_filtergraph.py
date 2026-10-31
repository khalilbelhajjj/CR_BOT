"""Text that reaches a filtergraph, and the two languages it must survive.

A filtergraph is a small language. ``:`` separates options, ``'`` quotes a
value, ``\\`` escapes and ``%`` introduces an expansion - and the strings CROS
puts into one come from a transcript a model produced and a template a human
typed. "So: it's 50% better" is an ordinary sentence and a broken filter.

The other language is the shell, and the defence there is that there isn't one:
the renderer builds an argument vector and runs it directly. These tests hold
both properties, because the escaping above would be the wrong escaping if a
shell were ever introduced underneath it.
"""

from __future__ import annotations

import io
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from cros.core.domain.enums import ContentType
from cros.core.policies import load_render_policy
from cros.core.ports.video import RenderRequest
from cros.core.render.models import (
    BurnCaptions,
    CaptionCue,
    Cut,
    DrawText,
    Position,
    RenderOp,
    RenderPlan,
    Trim,
)
from cros.infrastructure.fakes import InMemoryStorage
from cros.infrastructure.video import FfmpegRenderer
from cros.infrastructure.video.ffmpeg_renderer import _run

pytestmark = pytest.mark.security

SOURCE_KEY = "assets/1/source.mp4"

#: Everything that means something to a filtergraph, in one string.
HOSTILE = "So: it's 50% better \\ done"


class Recorder:
    """Records the argv and answers as ffprobe when asked to probe."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.workspace: Path | None = None
        self.captions: str | None = None

    def __call__(
        self, argv: list[str], timeout_s: int, cwd: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        if cwd is not None:
            self.workspace = Path(cwd)
            script = self.workspace / "captions.ass"
            if script.exists():
                self.captions = script.read_text(encoding="utf-8")
        if "-show_streams" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=(
                    '{"format": {"duration": "30.0"}, "streams": '
                    '[{"codec_type": "video", "codec_name": "h264", '
                    '"width": 1080, "height": 1920}]}'
                ),
                stderr="",
            )
        Path(argv[-1]).write_bytes(b"\x00\x00\x00 ftypisom" + b"x" * 4096)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    @property
    def chain(self) -> str:
        argv = next(argv for argv in self.calls if "-show_streams" not in argv)
        return argv[argv.index("-vf") + 1]


def _storage() -> InMemoryStorage:
    store = InMemoryStorage()
    store.put(SOURCE_KEY, io.BytesIO(b"source" * 100), content_type="video/mp4")
    return store


def _plan(*ops: RenderOp) -> RenderPlan:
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
        fps=None,
        ops=(Trim(start_s=Decimal("10.000"), end_s=Decimal("40.000")), *ops),
        template_name="vertical",
        template_version=1,
        renderer_version="ffmpeg-1.0",
    )


def _captions() -> BurnCaptions:
    return BurnCaptions(
        position=Position.BOTTOM,
        font_size_ratio=Decimal("0.045"),
        max_chars_per_line=42,
        max_lines=2,
        box_colour="#000000",
        text_colour="#FFFFFF",
    )


def _render(
    plan: RenderPlan, *, recorder: Recorder, hostile_captions: bool = False, **kwargs: Any
) -> None:
    text = "{\\an8}{\\c&HFF0000&}hidden" if hostile_captions else HOSTILE
    FfmpegRenderer(
        storage=_storage(),
        policy=load_render_policy(),
        ffmpeg_path=sys.executable,
        ffprobe_path=sys.executable,
        runner=recorder,
        **kwargs,
    ).render(
        RenderRequest(
            plan=plan,
            output_key="clips/1/clip.mp4",
            captions=(CaptionCue(Decimal("10.5"), Decimal("13.0"), text),),
        )
    )


# =============================================================================
# The filtergraph
# =============================================================================


def test_overlay_text_never_enters_the_filtergraph(tmp_path: Path) -> None:
    """Not escaped - absent. Inside a quoted value a backslash does not escape a
    quote, so the escaping this test used to assert was itself the hole: the
    brief line "There's a whole show business mode..." ended the value and the
    rest of the graph was parsed as text (2026-11-01). The text now reaches
    drawtext through ``textfile=``, and no byte of it is in the graph."""
    font = tmp_path / "f.ttf"
    font.write_bytes(b"font")
    recorder = Recorder()

    _render(
        _plan(
            DrawText(
                text=HOSTILE,
                position=Position.TOP,
                font_size_ratio=Decimal("0.035"),
                text_colour="#FFFFFF",
            )
        ),
        recorder=recorder,
        font_path=str(font),
    )

    chain = recorder.chain
    assert "textfile=text-" in chain
    assert "text='" not in chain
    for word in HOSTILE.split():
        if len(word) > 3:
            assert word not in chain, f"{word!r} reached the filtergraph"


def test_no_path_ever_enters_the_filtergraph() -> None:
    """Not escaped - absent. A filter argument is unescaped more than once on
    its way to the filter, and on Windows a path carries both characters that
    matter: the drive's colon separates options and the separators are
    backslashes. The first real render turned an ordinary temp path into
    ``UsersMSIAppDataLocal...``. Everything a filter needs by name is written
    into the workspace FFmpeg runs in, which leaves nothing to escape."""
    recorder = Recorder()

    _render(_plan(_captions()), recorder=recorder)

    chain = recorder.chain
    assert "ass=captions.ass" in chain
    assert "\\" not in chain and ":\\" not in chain
    assert recorder.workspace is not None
    assert (recorder.workspace / "captions.ass").parent == recorder.workspace


def test_caption_text_stays_in_its_own_file_and_never_reaches_the_graph() -> None:
    """The cues go into a subtitle script. Nothing a transcript said is ever a
    filter argument, which is the strongest version of this defence."""
    recorder = Recorder()

    _render(_plan(_captions()), recorder=recorder)

    for argv in recorder.calls:
        assert not any("50%" in argument for argument in argv)
    assert recorder.captions is not None
    assert "50%" in recorder.captions, "it is in the script, where it is data"


def test_override_blocks_in_transcript_text_are_neutralised() -> None:
    """``{...}`` is code in a subtitle script: it can move, recolour or hide
    the text. A transcript is model output and a template is hand-typed, so
    neither is trusted to contain only words."""
    recorder = Recorder()

    _render(_plan(_captions()), recorder=recorder, hostile_captions=True)

    assert recorder.captions is not None
    dialogue = recorder.captions.rsplit(",,", 1)[-1]
    assert "{" not in dialogue and "}" not in dialogue


# =============================================================================
# The shell that is not there
# =============================================================================


def test_the_runner_does_not_go_through_a_shell(tmp_path: Path) -> None:
    """If it did, the escaping above would be escaping for the wrong language."""
    marker = tmp_path / "pwned.txt"
    argv = [
        sys.executable,
        "-c",
        "print('ok')",
        f"&& echo pwned > {marker}",
    ]

    completed = _run(argv, 30)

    assert "ok" in completed.stdout
    assert not marker.exists(), "a shell would have created this"


def test_an_argument_vector_is_a_list_of_separate_arguments() -> None:
    """Whitespace in a path is an argument boundary only if something splits on
    it. Nothing here does."""
    completed = _run([sys.executable, "-c", "import sys; print(sys.argv[1])", "a b c"], 30)

    assert completed.stdout.strip() == "a b c", "the spaces did not split it into three"
