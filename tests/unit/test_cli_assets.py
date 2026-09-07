"""Telling two empty indexes apart.

An asset that indexed nothing prints the same three arrows as one that indexed
seven moments, and that is how six real assets went through the pipeline
looking like a success. The reason had been recorded the whole time; the
command that did the work simply never said it.

The judgement here is small and worth pinning: *why* the index is empty decides
whether there is anything to do about it.
"""

from __future__ import annotations

import uuid

import pytest

from cros.cli.assets import _discard, _guidance

pytestmark = pytest.mark.unit


class TestWhatToSayAboutAnEmptyIndex:
    def test_footage_nobody_speaks_in_is_sent_to_the_edit_planner(self) -> None:
        """The only one of the three cases with an answer. The detector ranks
        spans of a transcript; with no transcript it is the wrong tool, and no
        amount of re-driving makes it the right one."""
        guidance = _guidance(moments=0, segments=0)

        assert guidance is not None
        assert "--edit" in guidance
        assert "property of the media" in guidance

    def test_speech_that_cleared_no_floor_is_not_sent_anywhere(self) -> None:
        """A judgement about footage the detector could read. The recorded
        reason names the factor; there is no second tool to suggest, and
        suggesting one would be advice to run a model over material a cheaper
        answer already covered."""
        assert _guidance(moments=0, segments=42) is None

    def test_an_asset_with_moments_is_told_nothing(self) -> None:
        assert _guidance(moments=3, segments=42) is None

    def test_moments_without_a_transcript_are_still_moments(self) -> None:
        """Defensive rather than reachable today: a detector that some day ranks
        something other than words must not be told its output is a mistake."""
        assert _guidance(moments=3, segments=0) is None


class TestClosingAFaultNeedsAnAccountOfWhy:
    def test_discard_without_a_reason_refuses_before_it_touches_anything(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The store is never reached, so this needs no database: the check is
        the point. A closed fault with no reason is indistinguishable a month
        later from one swept under the carpet, and the only moment anybody
        knows why is the moment they type the command."""
        code = _discard(uuid.uuid4(), None)

        assert code == 2
        assert "--reason" in capsys.readouterr().err
