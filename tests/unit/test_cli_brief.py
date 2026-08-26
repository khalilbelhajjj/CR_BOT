"""Handing CROS a brief you already have the text of.

The third shape a brief arrives in. A file in a Drive folder is polled, a Drive
document link is fetched, and text on the page the operator is reading had no
ingress at all except pasting it into Telegram - the right interface from a
phone and the wrong one from the keyboard they are already at.

What is worth pinning here is small and easy to get wrong: that the same words
submitted twice are the same campaign, that the title is the operator's rather
than a guess, and that an empty brief is refused before a row or a model call
happens.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from cros.cli import brief as cli

pytestmark = pytest.mark.unit

BRIEF = """SEGA - Crazy Taxi: World Tour

Post clips from the multiplayer trailer. Tag @crazytaxi_game.
"""


class Ingested:
    """Stands in for the ingest task, remembering what it was handed."""

    def __init__(self, *, created: bool = True) -> None:
        self.calls: list[dict[str, Any]] = []
        self._created = created

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"campaign_id": "01a03e26-3f4d-758c-8fc0-6d7f80947008", "created": self._created}

    @property
    def only(self) -> dict[str, Any]:
        assert len(self.calls) == 1
        return self.calls[0]


@pytest.fixture
def ingest(monkeypatch: pytest.MonkeyPatch) -> Ingested:
    recorded = Ingested()
    monkeypatch.setattr(cli, "ingest_campaign", recorded)
    return recorded


@pytest.fixture
def brief_file(tmp_path: Path) -> Path:
    path = tmp_path / "brief.txt"
    path.write_text(BRIEF, encoding="utf-8")
    return path


def test_the_brief_is_stored_exactly_as_it_was_given(ingest: Ingested, brief_file: Path) -> None:
    """Verbatim, because every later decision is reproducible only if the
    original survives - the parser reads it, it does not replace it."""
    assert cli.main(["--file", str(brief_file)]) == 0

    assert ingest.only["raw_brief"] == BRIEF


def test_the_title_defaults_to_the_first_line_that_says_something(
    ingest: Ingested, brief_file: Path
) -> None:
    assert cli.main(["--file", str(brief_file)]) == 0

    assert ingest.only["title"] == "SEGA - Crazy Taxi: World Tour"


def test_a_given_title_wins(ingest: Ingested, brief_file: Path) -> None:
    """The title is on every card and log line long before anything is parsed,
    so the operator gets to choose it."""
    assert cli.main(["--file", str(brief_file), "--title", "Crazy Taxi"]) == 0

    assert ingest.only["title"] == "Crazy Taxi"


def test_a_long_first_line_is_trimmed_rather_than_carried_whole(
    ingest: Ingested, tmp_path: Path
) -> None:
    path = tmp_path / "long.txt"
    path.write_text("x" * 500, encoding="utf-8")

    assert cli.main(["--file", str(path)]) == 0

    assert len(ingest.only["title"]) == cli.MAX_TITLE_CHARS


def test_the_same_brief_twice_is_the_same_campaign(ingest: Ingested, brief_file: Path) -> None:
    """Claimed on the hash of its own text, so a re-submission finds the
    campaign that already exists instead of splitting its history in two."""
    cli.main(["--file", str(brief_file)])
    cli.main(["--file", str(brief_file), "--title", "A different name"])

    first, second = ingest.calls
    assert first["external_id"] == second["external_id"]


def test_an_empty_brief_is_refused_before_anything_is_written(
    ingest: Ingested, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "empty.txt"
    path.write_text("   \n\n  ", encoding="utf-8")

    assert cli.main(["--file", str(path)]) == 1

    assert not ingest.calls
    assert "empty" in capsys.readouterr().err


def test_a_file_that_is_not_there_fails_without_a_traceback(
    ingest: Ingested, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An operator mistyping a path should read one line, not a stack."""
    assert cli.main(["--file", str(tmp_path / "nope.txt")]) == 1

    assert not ingest.calls
    assert capsys.readouterr().err.startswith("error:")


def test_stdin_is_a_source(
    ingest: Ingested, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A brief is usually already on the clipboard, and a temporary file whose
    only purpose is to be read once is a step that exists for the software."""
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(BRIEF))

    assert cli.main(["--file", "-"]) == 0

    assert ingest.only["raw_brief"] == BRIEF


def test_a_duplicate_is_reported_as_known_rather_than_as_a_failure(
    monkeypatch: pytest.MonkeyPatch, brief_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "ingest_campaign", Ingested(created=False))

    assert cli.main(["--file", str(brief_file)]) == 0

    assert "Already known" in capsys.readouterr().out
