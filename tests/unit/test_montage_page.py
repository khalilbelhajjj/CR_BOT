"""The montage page: what it offers, and - mostly - what it refuses to offer.

The page's whole value is that a button on it means something will happen, so
the tests that matter are the ones that would catch a button that cannot work:

* **a task name nothing has registered.** The failure this project has already
  paid for twice: the broker accepts the message, no worker claims it, and the
  page says "queued for the worker" about nothing. Asserted against the app's
  own registry rather than against a list written here.
* **a state the pipeline has no step for.** A button drawn from a table that
  has drifted from ``pipeline.ASSET_STEPS`` queues a task which immediately
  refuses, which is indistinguishable on screen from a dead button.
* **an indexed asset that has already been cut.** Two of the four assets on
  this machine are in that position and were swept at ``attempt: 3`` for a
  no-op for days. The page must print the planner's refusal, not a press.
* **a state covered by neither table**, which draws no button *and* no
  explanation - the exact shape of "approve ne fait rien".
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from cros.api import montage
from cros.core.domain.enums import AssetState, ClipState

pytestmark = pytest.mark.unit


# =============================================================================
# Every name this page sends is a name a worker answers
# =============================================================================


def test_every_task_the_page_dispatches_is_registered() -> None:
    from cros.infrastructure.workers.celery_app import celery_app

    celery_app.loader.import_default_modules()
    named = {step.task for step in montage._ASSET_STEPS.values()} | {
        step.task for step in montage._CLIP_STEPS.values()
    }
    # The two the routes send directly rather than through a step table.
    named |= {"cros.critical.advance_asset", "cros.critical.ingest_from_drive"}

    missing = sorted(name for name in named if name not in celery_app.tasks)

    assert not missing, (
        "the montage page sends these and no worker registers them, so the "
        f"broker takes the message and nobody runs it: {missing}"
    )


# =============================================================================
# The step tables are the pipeline's, not a second copy of it
# =============================================================================


def test_the_asset_steps_are_the_pipeline_steps_plus_the_human_reopen() -> None:
    """``FAILED`` is the one addition and it is deliberate.

    The pipeline has no step keyed on ``FAILED`` on purpose - nothing automatic
    reopens a failure - so the retry is the one button here that is not a
    pipeline step. Anything *else* appearing in this difference is drift.
    """
    from cros.infrastructure.workers.pipeline import ASSET_STEPS

    assert set(montage._ASSET_STEPS) - {AssetState.FAILED.value} == set(ASSET_STEPS)


def test_the_clip_steps_are_exactly_the_pipeline_steps() -> None:
    from cros.infrastructure.workers.pipeline import CLIP_STEPS

    assert set(montage._CLIP_STEPS) == set(CLIP_STEPS)


def test_every_asset_state_either_offers_a_step_or_says_what_it_waits_for() -> None:
    """No silent state. A card with no button and no sentence is the defect."""
    covered = set(montage._ASSET_STEPS) | set(montage._ASSET_WAITS)
    uncovered = {state.value for state in AssetState} - covered

    assert not uncovered, f"these asset states draw nothing and explain nothing: {uncovered}"


def test_every_clip_state_a_clip_can_wait_in_is_accounted_for() -> None:
    """The clip states the montage page can meet, and not the publishing ones.

    A clip past ``HUMAN_APPROVED`` belongs to the publishing pipeline and this
    page only lists it; the states it must have an answer for are the ones a
    clip reaches on its way out of an asset.
    """
    reachable = {
        ClipState.MOMENT_DETECTED.value,
        ClipState.CLIP_GENERATED.value,
        ClipState.QC_PENDING.value,
        ClipState.VIDEO_REVIEW_REQUIRED.value,
        ClipState.QC_FAILED.value,
    }
    covered = set(montage._CLIP_STEPS) | set(montage._CLIP_WAITS)

    assert reachable <= covered, f"unaccounted for: {reachable - covered}"


# =============================================================================
# The view model
# =============================================================================


class _FakeAsset:
    """What ``_asset_json`` reads, and nothing else.

    A stand-in rather than a real row because ``_asset_json`` is pure - it takes
    what the route already read - and building an ``Asset`` through a session
    here would test SQLAlchemy.
    """

    def __init__(self, **fields: Any) -> None:
        self.id = fields.get("id", uuid.uuid4())
        self.campaign_id = fields.get("campaign_id")
        self.state = fields.get("state", AssetState.INDEXED.value)
        self.state_reason = fields.get("state_reason")
        self.state_changed_at = fields.get("state_changed_at", datetime.now(UTC))
        self.source_url = fields.get("source_url")
        self.media_type = fields.get("media_type", "video/mp4")
        self.size_bytes = fields.get("size_bytes")
        self.duration_s = fields.get("duration_s")
        self.width = fields.get("width")
        self.height = fields.get("height")
        self.carries_subtitles = fields.get("carries_subtitles", False)
        self.extra = fields.get("extra", {})
        self.created_at = fields.get("created_at", datetime.now(UTC))


class _FakeClip:
    def __init__(self, **fields: Any) -> None:
        self.id = fields.get("id", uuid.uuid4())
        self.state = fields.get("state", ClipState.MOMENT_DETECTED.value)
        self.state_reason = fields.get("state_reason")
        self.duration_s = fields.get("duration_s")
        self.width = fields.get("width")
        self.height = fields.get("height")
        self.size_bytes = fields.get("size_bytes")
        self.renderer_version = fields.get("renderer_version")
        self.storage_key = fields.get("storage_key")
        self.assembled_from = fields.get("assembled_from")
        self.hook_card = fields.get("hook_card")


#: The two shapes ``assembled_from`` carries, as the real rows carry them. Read
#: off this machine 2026-10-02: four clips hold the first, two hold the second.
_ARITHMETIC = [{"moment_id": str(uuid.uuid4()), "start_s": "20.200", "end_s": "26.200"}]
_MODEL_CUT = [
    {
        "role": "HOOK",
        "why": "Opens on an unexplained contradiction, so the viewer needs the answer.",
        "text": "Lost the account after a perfect month.",
        "start_s": "4.100",
        "end_s": "9.800",
    },
    {"role": "PAYOFF", "why": "Answers it.", "text": "The rule nobody reads.", "start_s": "31.0"},
]


def _json(asset: Any, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("moments", 0)
    kwargs.setdefault("clips", [])
    return montage._asset_json(asset, **kwargs)


def test_a_stored_asset_is_offered_its_next_step() -> None:
    row = _json(_FakeAsset(state=AssetState.STORED.value))

    assert row["next"] == {"label": "Transcribe it", "task": "cros.critical.advance_asset"}


def test_a_downloading_asset_is_offered_nothing_and_told_why() -> None:
    row = _json(_FakeAsset(state=AssetState.DOWNLOADING.value))

    assert row["next"] is None
    assert "download" in (row["waiting_for"] or "").lower()


def test_an_indexed_asset_the_planner_refuses_loses_its_button_and_keeps_the_reason() -> None:
    """The defect this check exists for is a *present* button, not an absent one.

    ``INDEXED`` is where an asset stays after its first clip - there is no
    "indexed and cut" - so the table goes on naming a step for it for ever. The
    refusal is the planner's own sentence, passed in by the reader.
    """
    refusal = "already cut into 4 clip(s); another one is a command somebody types"
    row = _json(_FakeAsset(state=AssetState.INDEXED.value), refusal=refusal)

    assert row["next"] is None
    assert row["waiting_for"] == refusal


def test_a_stored_asset_loses_its_button_when_the_image_has_no_transcriber(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``[transcription]`` is left out of the image on purpose - it runs on the
    host where the GPU is - so an asset taken in from the page stops at
    ``STORED`` and "Transcribe it" would queue a refusal. The sentence has to
    carry the command *and the id*, or it sends the operator hunting."""
    montage._can_transcribe.cache_clear()
    monkeypatch.setattr(montage, "_can_transcribe", lambda: False)

    class _Session:
        pass

    asset = _FakeAsset(state=AssetState.STORED.value)
    refusal = montage._refusal(_Session(), asset)  # type: ignore[arg-type]
    row = _json(asset, refusal=refusal)

    assert row["next"] is None
    assert "runs on the host" in (row["waiting_for"] or "")
    assert f"--advance {asset.id}" in (row["waiting_for"] or "")


def test_a_stored_asset_keeps_its_button_where_a_transcriber_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    montage._can_transcribe.cache_clear()
    monkeypatch.setattr(montage, "_can_transcribe", lambda: True)

    class _Session:
        pass

    assert montage._refusal(_Session(), _FakeAsset(state=AssetState.STORED.value)) is None  # type: ignore[arg-type]


def test_an_indexed_asset_the_planner_accepts_keeps_its_button() -> None:
    row = _json(_FakeAsset(state=AssetState.INDEXED.value), refusal=None)

    assert row["next"] == {"label": "Cut it into clips", "task": "cros.critical.advance_asset"}


def test_a_clip_waiting_to_be_watched_offers_no_step_and_points_at_the_queue() -> None:
    row = _json(
        _FakeAsset(),
        clips=[_FakeClip(state=ClipState.VIDEO_REVIEW_REQUIRED.value)],
        refusal="already cut into 1 clip(s)",
    )
    clip = row["clips"][0]

    assert clip["next"] is None
    assert "Clips page" in (clip["waiting_for"] or "")


def test_a_clip_at_moment_detected_is_offered_the_render() -> None:
    row = _json(_FakeAsset(), clips=[_FakeClip(state=ClipState.MOMENT_DETECTED.value)])

    assert row["clips"][0]["next"] == {
        "label": "Render it",
        "task": "cros.critical.generate_clip",
    }


# =============================================================================
# The page itself
# =============================================================================


def test_an_empty_page_says_what_to_do_rather_than_nothing() -> None:
    html = montage._page([], [], ())

    assert "Paste a media URL or a Drive link" in html


def test_the_page_draws_its_bar_in_the_document_and_not_in_its_stylesheet() -> None:
    """The same failure the board paid for: a nav interpolated one line early,
    inside the ``<style>`` block, draws nothing and breaks the rule it lands in."""
    html = montage._page([], [], ())
    body = html.split("</style>", 1)[-1]

    assert '<nav class="cros">' in body
    assert '<a class="on" href="/montage">' in html


def test_a_hostile_note_is_escaped_rather_than_rendered() -> None:
    """Every string on this card came from outside - a filename, a pasted URL."""
    row = _json(
        _FakeAsset(
            state=AssetState.STORED.value,
            extra={"note": '<script>alert("x")</script>'},
        )
    )
    html = montage._page([row], [], ())

    assert "<script>alert" not in html
    assert "&lt;script&gt;" in html


def test_the_card_carries_the_ids_its_buttons_send() -> None:
    asset_id = uuid.uuid4()
    clip_id = uuid.uuid4()
    row = _json(
        _FakeAsset(id=asset_id, state=AssetState.STORED.value),
        clips=[_FakeClip(id=clip_id, state=ClipState.CLIP_GENERATED.value)],
    )
    html = montage._page([row], [], ())

    assert f'data-kind="asset" data-id="{asset_id}"' in html
    assert f'data-kind="clip" data-id="{clip_id}"' in html


def test_the_counts_in_the_heading_are_the_rows_and_not_a_guess() -> None:
    rows = [
        _json(_FakeAsset(state=AssetState.STORED.value), clips=[_FakeClip(), _FakeClip()]),
        _json(_FakeAsset(state=AssetState.PURGED.value)),
    ]
    html = montage._page(rows, [], ())

    assert "2 pieces of footage, 2 clip(s)" in html
    # One of the two can be carried further; the purged one cannot.
    assert "1 of 2 can be carried further" in html


# =============================================================================
# The model's edit, which is the half worth showing
# =============================================================================


def test_a_clip_cut_by_arithmetic_is_not_claimed_as_a_model_edit() -> None:
    """The two shapes differ by one key and the page's claim rests on it.

    ``cut_asset`` writes ``{moment_id, start_s, end_s}`` - the top five ranked
    moments in chronological order, and nothing read the words. Marking that
    "model cut" would be the page inventing a provenance.
    """
    row = _json(_FakeAsset(), clips=[_FakeClip(assembled_from=_ARITHMETIC)])
    clip = row["clips"][0]

    assert clip["edited_by_model"] is False
    assert montage._reasoning(clip) == ""


def test_a_clip_cut_by_the_model_carries_its_roles_and_its_reasons() -> None:
    row = _json(_FakeAsset(), clips=[_FakeClip(assembled_from=_MODEL_CUT, hook_card="One rule")])
    clip = row["clips"][0]

    assert clip["edited_by_model"] is True
    assert [piece["role"] for piece in clip["pieces"]] == ["HOOK", "PAYOFF"]

    html = montage._reasoning(clip)
    assert "2 cut(s), chosen by the model" in html
    assert "unexplained contradiction" in html
    assert "One rule" in html


def test_a_clip_with_no_assembly_claims_nothing() -> None:
    """A single-moment clip has no pieces at all, and must not read as a defect."""
    row = _json(_FakeAsset(), clips=[_FakeClip(assembled_from=None)])
    clip = row["clips"][0]

    assert clip["pieces"] == []
    assert clip["edited_by_model"] is False


def test_the_reasoning_escapes_what_the_model_wrote() -> None:
    """Every word in it came out of a model, which is outside input like any
    other - and it is rendered inside the page rather than in an attribute."""
    hostile = [{"role": "HOOK", "why": '<img src=x onerror="alert(1)">', "text": "</q><script>"}]
    row = _json(_FakeAsset(), clips=[_FakeClip(assembled_from=hostile)])

    html = montage._reasoning(row["clips"][0])

    assert "<img src=x" not in html
    assert "<script>" not in html
    assert "&lt;img" in html


def test_an_unknown_role_is_shown_rather_than_dropped() -> None:
    """The editor's vocabulary may grow; a role nobody tinted is still readable."""
    row = _json(
        _FakeAsset(),
        clips=[_FakeClip(assembled_from=[{"role": "COLDOPEN", "why": "it opens cold"}])],
    )

    html = montage._reasoning(row["clips"][0])

    assert "COLDOPEN" in html
    assert "it opens cold" in html


# =============================================================================
# The montage block: one form per campaign the editor could work on
# =============================================================================


def test_a_campaign_with_transcripts_gets_a_form_carrying_its_id() -> None:
    campaign_id = str(uuid.uuid4())
    html = montage._montage_block(
        [
            {
                "campaign_id": campaign_id,
                "title": "AiXFunded RULES",
                "state": "ACTIVE",
                "sources": 3,
                "refusal": None,
            }
        ],
        ("aixfunded-edit", "mw4"),
    )

    assert f'data-campaign="{campaign_id}"' in html
    assert 'value="aixfunded-edit"' in html
    assert "3 transcript(s)" in html


def test_a_campaign_the_editor_would_refuse_gets_the_sentence_and_no_form() -> None:
    html = montage._montage_block(
        [
            {
                "campaign_id": str(uuid.uuid4()),
                "title": "FundingPips - Clipping",
                "state": "ACTIVE",
                "sources": 0,
                "refusal": "this campaign has no transcribed footage to edit",
            }
        ],
        ("aixfunded-edit",),
    )

    assert "no transcribed footage to edit" in html
    assert "<form" not in html


def test_no_active_template_is_said_rather_than_offered_as_an_empty_select() -> None:
    html = montage._montage_block(
        [
            {
                "campaign_id": str(uuid.uuid4()),
                "title": "Anything",
                "state": "ACTIVE",
                "sources": 2,
                "refusal": None,
            }
        ],
        (),
    )

    assert "nothing to cut" in html
    assert "<form" not in html


def test_footage_belonging_to_no_campaign_says_why_the_model_cannot_help() -> None:
    html = montage._montage_block([], ("aixfunded-edit",))

    assert "belongs to a campaign" in html
    assert "<form" not in html


def test_the_heading_counts_the_model_cut_clips() -> None:
    rows = [
        _json(_FakeAsset(), clips=[_FakeClip(assembled_from=_MODEL_CUT)]),
        _json(_FakeAsset(), clips=[_FakeClip(assembled_from=_ARITHMETIC)]),
    ]

    html = montage._page(rows, [], ())

    assert "1 of them cut by the model" in html


def test_the_card_lists_the_strong_moments_the_source_is_known_for() -> None:
    from cros.api.montage import _strong_block

    html = _strong_block(
        [
            {
                "moment_id": "m",
                "start_s": 10.36,
                "end_s": 12.44,
                "score": 0.8,
                "text": "Why did <they> ban you?",
                "reason": "asks a question. Judge 10/10 - a contradiction.",
            }
        ]
    )

    assert "Strong moments in the source" in html
    assert "#1" in html and "10.4-12.4s" in html
    assert "Why did &lt;they&gt; ban you?" in html, "the transcript is escaped, never trusted"
    assert "Judge 10/10" in html


def test_an_asset_with_no_index_shows_no_strong_moments() -> None:
    from cros.api.montage import _strong_block

    assert _strong_block([]) == ""
