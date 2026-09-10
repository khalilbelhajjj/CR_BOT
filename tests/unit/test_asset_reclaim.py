"""When the source footage may be deleted, and when it may not.

Source video is the largest thing CROS stores and the shortest-lived thing it
needs: a campaign hands out gigabytes, one or two clips are cut, and after
those are live the original is dead weight in a bucket that only ever grew.

The rule is two conditions, and the second is the one worth arguing about.
"""

from __future__ import annotations

import pytest

from cros.core.domain.enums import ClipState
from cros.infrastructure.workers.asset_tasks import reclaim_refusal

pytestmark = pytest.mark.unit

_LIVE = ClipState.PUBLISHED.value


class TestWhenTheSourceMayGo:
    def test_one_published_clip_and_nothing_else_is_enough(self) -> None:
        assert reclaim_refusal([_LIVE]) is None

    def test_published_beside_finished_failures_is_still_enough(self) -> None:
        """The asset did its job. A rejected sibling does not undo that."""
        assert (
            reclaim_refusal([_LIVE, ClipState.HUMAN_REJECTED.value, ClipState.QC_FAILED.value])
            is None
        )


class TestWhenItMustBeKept:
    def test_nothing_published_yet_keeps_the_bytes(self) -> None:
        assert reclaim_refusal([ClipState.QC_PENDING.value]) is not None

    def test_a_rejected_clip_alone_keeps_the_bytes(self) -> None:
        """The operator may still re-cut it, and a variant reads the source.

        This is the case a "no clip is pending" rule would have deleted, and
        the next thing the operator did would have failed on a missing object.
        """
        refusal = reclaim_refusal([ClipState.HUMAN_REJECTED.value])

        assert refusal is not None
        assert "published" in refusal

    def test_an_asset_with_no_clips_at_all_keeps_the_bytes(self) -> None:
        """Footage ingested and not yet cut. Deleting it would be the worst
        possible moment: the operator has paid to download it and has nothing."""
        assert reclaim_refusal([]) is not None

    @pytest.mark.parametrize(
        "in_flight",
        [
            ClipState.ASSET_INGESTED.value,
            ClipState.CLIP_GENERATED.value,
            ClipState.QC_PENDING.value,
            ClipState.VIDEO_REVIEW_REQUIRED.value,
            ClipState.HUMAN_APPROVED.value,
            ClipState.PUBLISH_PENDING.value,
        ],
    )
    def test_any_unfinished_sibling_keeps_the_bytes(self, in_flight: str) -> None:
        """One clip live and another mid-render still needs the source."""
        refusal = reclaim_refusal([_LIVE, in_flight])

        assert refusal is not None
        assert in_flight in refusal

    def test_the_refusal_names_which_state_is_holding_it(self) -> None:
        refusal = reclaim_refusal([_LIVE, ClipState.QC_PENDING.value])

        assert refusal is not None
        assert "in flight" in refusal
