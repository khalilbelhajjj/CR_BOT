"""What an asset is cut into when nobody is asked (SPEC 23).

This is the rule a timer runs, so what it *refuses* matters more than what it
cuts. Each refusal below is a way the automatic path could have produced
something nobody wanted, silently, on a schedule.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from cros.core.content.cutting import DEFAULT_PIECES, plan_cut

pytestmark = pytest.mark.unit


def _ranked(count: int, *, starts: tuple[float, ...] | None = None):
    """``count`` moments, best first, with start times in whatever order."""
    ids = tuple(f"m{index}" for index in range(count))
    at = starts if starts is not None else tuple(float(index * 30) for index in range(count))
    return ids, tuple(Decimal(str(value)) for value in at)


class TestItRefuses:
    def test_an_asset_that_already_has_a_clip(self) -> None:
        """The asset keeps its state after being cut - there is no state for
        "indexed and cut" - so a sweeper sees it again on every tick. Without
        this it would cut a new clip from the same five moments for ever."""
        ids, starts = _ranked(10)

        plan = plan_cut(
            ranked_moment_ids=ids,
            ranked_starts=starts,
            campaign_template="mw4",
            available_templates=("mw4",),
            already_cut=1,
        )

        assert not plan.can_cut
        assert "already cut" in plan.refusal

    def test_when_two_templates_could_apply_and_nobody_chose(self) -> None:
        """Two templates are two different products. Picking either is a
        decision, and the wrong one on a campaign that requires a watermark is
        a clip the planner refuses to render at all."""
        ids, starts = _ranked(10)

        plan = plan_cut(
            ranked_moment_ids=ids,
            ranked_starts=starts,
            campaign_template=None,
            available_templates=("mw4", "vertical"),
            already_cut=0,
        )

        assert not plan.can_cut
        assert "mw4" in plan.refusal and "vertical" in plan.refusal, (
            "the refusal has to name the candidates, or it is not a question anybody can answer"
        )

    def test_when_the_detector_found_too_little_to_edit(self) -> None:
        ids, starts = _ranked(1)

        plan = plan_cut(
            ranked_moment_ids=ids,
            ranked_starts=starts,
            campaign_template="mw4",
            available_templates=("mw4",),
            already_cut=0,
        )

        assert not plan.can_cut
        assert "1 moment(s)" in plan.refusal

    def test_when_no_template_exists_at_all(self) -> None:
        ids, starts = _ranked(10)

        plan = plan_cut(
            ranked_moment_ids=ids,
            ranked_starts=starts,
            campaign_template=None,
            available_templates=(),
            already_cut=0,
        )

        assert not plan.can_cut
        assert "no active template" in plan.refusal


class TestItCuts:
    def test_one_template_is_not_a_decision(self) -> None:
        """Refusing when there is nothing to choose between would be a question
        with one answer, asked on a schedule."""
        ids, starts = _ranked(10)

        plan = plan_cut(
            ranked_moment_ids=ids,
            ranked_starts=starts,
            campaign_template=None,
            available_templates=("mw4",),
            already_cut=0,
        )

        assert plan.can_cut
        assert plan.template_name == "mw4"

    def test_the_campaign_s_choice_beats_the_only_candidate(self) -> None:
        ids, starts = _ranked(10)

        plan = plan_cut(
            ranked_moment_ids=ids,
            ranked_starts=starts,
            campaign_template="mw4",
            available_templates=("vertical",),
            already_cut=0,
        )

        assert plan.template_name == "mw4"

    def test_it_takes_the_top_of_the_ranking(self) -> None:
        ids, starts = _ranked(10)

        plan = plan_cut(
            ranked_moment_ids=ids,
            ranked_starts=starts,
            campaign_template="mw4",
            available_templates=("mw4",),
            already_cut=0,
        )

        assert len(plan.moment_ids) == DEFAULT_PIECES
        assert set(plan.moment_ids) == {"m0", "m1", "m2", "m3", "m4"}

    def test_it_plays_them_in_the_order_they_happened(self) -> None:
        """Ranked to choose, chronological to play.

        The detector's best moment is often not the earliest. A montage whose
        shots run in score order is a highlight reel played backwards, and on
        gameplay it reads as five unrelated clips rather than one match.
        """
        ids, starts = _ranked(5, starts=(200.0, 10.0, 150.0, 40.0, 90.0))

        plan = plan_cut(
            ranked_moment_ids=ids,
            ranked_starts=starts,
            campaign_template="mw4",
            available_templates=("mw4",),
            already_cut=0,
        )

        assert plan.moment_ids == ("m1", "m3", "m4", "m2", "m0")


class TestItChoosesFromTheStrongMoments:
    """The index already ranks the source's strong moments; this only chooses."""

    def test_a_spoken_source_opens_on_its_best_moment(self) -> None:
        ids, starts = _ranked(5, starts=(90.0, 10.0, 150.0, 40.0, 200.0))

        plan = plan_cut(
            ranked_moment_ids=ids,
            ranked_starts=starts,
            campaign_template="mw4",
            available_templates=("mw4",),
            already_cut=0,
            open_on_best=True,
        )

        # The best (m0, at 90s) first; the rest in the order they were said.
        assert plan.moment_ids == ("m0", "m1", "m3", "m2", "m4")

    def test_fewer_moments_than_the_gate_s_passages_is_refused(self) -> None:
        ids, starts = _ranked(2)

        plan = plan_cut(
            ranked_moment_ids=ids,
            ranked_starts=starts,
            campaign_template="mw4",
            available_templates=("mw4",),
            already_cut=0,
            min_pieces=3,
        )

        assert not plan.can_cut
        assert "needs 3" in plan.refusal

    def test_one_moment_too_long_for_the_rest_is_refused_before_a_render(self) -> None:
        ids, starts = _ranked(3, starts=(0.0, 30.0, 60.0))
        ends = tuple(Decimal(value) for value in ("6", "32.5", "62.5"))

        plan = plan_cut(
            ranked_moment_ids=ids,
            ranked_starts=starts,
            ranked_ends=ends,
            campaign_template="mw4",
            available_templates=("mw4",),
            already_cut=0,
            min_pieces=3,
            max_share=Decimal("0.40"),
        )

        assert not plan.can_cut
        assert "originality gate" in plan.refusal

    def test_the_brief_s_ceiling_binds_the_montage(self) -> None:
        """The best moments that fit together; one too long for what is left is
        skipped, not the end of the choice."""
        ids, starts = _ranked(5, starts=(0.0, 20.0, 40.0, 60.0, 80.0))
        ends = tuple(Decimal(value) for value in ("6", "26", "42", "65", "86"))

        plan = plan_cut(
            ranked_moment_ids=ids,
            ranked_starts=starts,
            ranked_ends=ends,
            campaign_template="mw4",
            available_templates=("mw4",),
            already_cut=0,
            max_total_s=Decimal("15"),
        )

        # 6 + 6 = 12, then 2 -> 14; m3 (5s) and m4 (6s) no longer fit.
        assert set(plan.moment_ids) == {"m0", "m1", "m2"}

    def test_a_montage_short_of_the_brief_s_floor_is_refused_not_padded(self) -> None:
        ids, starts = _ranked(3, starts=(0.0, 20.0, 40.0))
        ends = tuple(Decimal(value) for value in ("3", "23", "43"))

        plan = plan_cut(
            ranked_moment_ids=ids,
            ranked_starts=starts,
            ranked_ends=ends,
            campaign_template="mw4",
            available_templates=("mw4",),
            already_cut=0,
            min_total_s=Decimal("20"),
        )

        assert not plan.can_cut
        assert "at least 20s" in plan.refusal
