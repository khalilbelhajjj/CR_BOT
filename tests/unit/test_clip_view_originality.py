"""What a clip view says about the originality verdict QC recorded."""

from __future__ import annotations

import uuid

from cros.control.views import ClipView


def _view(originality: dict[str, object] | None) -> ClipView:
    return ClipView(
        clip_id=uuid.uuid4(),
        state="VIDEO_REVIEW_REQUIRED",
        content_type="B_CREATIVE_CLIP",
        originality=originality,
    )


def test_a_clip_never_checked_is_not_original() -> None:
    view = _view(None)
    assert not view.original
    assert "Never checked" in view.originality_says


def test_a_failed_verdict_names_its_failures() -> None:
    view = _view({"passed": False, "failures": ["one passage is 100% of the clip"]})
    assert not view.original
    assert "one passage is 100% of the clip" in view.originality_says


def test_a_passed_verdict_is_original() -> None:
    view = _view({"passed": True, "passages": 5, "longest_s": "6.000", "failures": []})
    assert view.original
    assert "5 passages" in view.originality_says
