"""The clip page, and the one thing it must never do quietly.

A clip card exists so somebody can watch a montage before approving it. The
failure that matters is therefore not a broken layout: it is a card that offers
"Approve" over a player that will not play, with nothing saying so. That is
asserted here, along with the escaping - a campaign title on this page came
from an advertiser's own brief - and the edit notes, which are the only place
the page says what the edit *did* to the footage.
"""

from __future__ import annotations

from typing import Any

from cros.api import clips as page


def _clip(**kwargs: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "clip_id": "01a0-abc",
        "campaign_title": "A campaign",
        "content_type": "TYPE_A",
        "template": "vertical v1",
        "duration_s": 31.25,
        "frame": "1080x1920",
        "card": "QC passed.",
        "buttons": [{"action_id": "a1", "label": "Approve"}],
        "media": "http://127.0.0.1:9000/clip.mp4?sig=x",
        "edit_notes": [],
    }
    base.update(kwargs)
    return base


def test_a_clip_with_a_file_is_offered_as_something_to_play() -> None:
    card = page._card(_clip())
    assert "<video" in card
    assert "clip.mp4" in card


def test_a_clip_with_no_file_says_so_where_the_video_would_be() -> None:
    """The card still carries the decision - the operator may know the clip
    from elsewhere - but it must never imply a video is above the buttons."""
    card = page._card(_clip(media=None))
    assert "<video" not in card
    assert "no playable file" in card


def test_what_the_edit_did_is_printed_beside_the_player() -> None:
    """Silence cut out of the middle of a sentence is visible in the video and
    was visible nowhere else. A person approving a montage can check the claim
    against the frames only if the claim is on the page."""
    card = page._card(_clip(edit_notes=["1.8s of silence removed", "the crop follows the speaker"]))
    assert "1.8s of silence removed" in card
    assert "the crop follows the speaker" in card


def test_the_hook_is_shown_because_it_is_judgeable_before_watching() -> None:
    card = page._card(_clip(hook_card="POV: you just quit"))
    assert "POV: you just quit" in card


def test_a_campaign_title_from_a_brief_cannot_inject_markup() -> None:
    card = page._card(_clip(campaign_title="<script>alert(1)</script>"))
    assert "<script>" not in card
    assert "&lt;script&gt;" in card


def test_a_presigned_url_cannot_break_out_of_the_src_attribute() -> None:
    card = page._card(_clip(media='http://x/" onerror="steal()'))
    assert 'onerror="steal()"' not in card


def test_a_clip_that_belongs_to_no_campaign_is_legitimate_and_says_so() -> None:
    card = page._card(_clip(campaign_title=None))
    assert "No campaign" in card


def test_an_empty_queue_is_a_sentence_not_a_blank_page() -> None:
    html = page._page({"total": 0, "clips": [], "offset": 0, "next_offset": None})
    assert "No clip is waiting" in html


def test_one_clip_is_not_called_clips() -> None:
    html = page._page({"total": 1, "clips": [_clip()], "offset": 0, "next_offset": None})
    assert "1 clip to watch" in html


def test_the_page_carries_the_token_its_buttons_need() -> None:
    html = page._page({"total": 1, "clips": [_clip()], "offset": 0, "next_offset": None})
    assert page.board_token() in html


def test_the_buttons_have_a_colour_their_text_can_be_read_on() -> None:
    """On 2026-10-22 every clip button was white text on white: the colour it
    named, ``--paper``, had left the palette. A variable that does not exist
    is a silent failure in CSS, so the page must not name one."""
    html = page._page({"total": 1, "clips": [_clip()], "offset": 0, "next_offset": None})
    assert "var(--paper)" not in html


def test_a_refusal_does_not_look_like_the_approval_beside_it() -> None:
    clip = _clip(
        buttons=[
            {"action_id": "a1", "label": "Approve"},
            {"action_id": "a2", "label": "✗ Bad cut"},
        ]
    )
    html = page._page({"total": 1, "clips": [clip], "offset": 0, "next_offset": None})
    assert '<button class="go" data-action="a1">Approve</button>' in html
    assert '<button class="go no" data-action="a2">✗ Bad cut</button>' in html


def test_an_unoriginal_clip_says_why_it_cannot_be_approved() -> None:
    """Approve is withheld from it, so the reason must be on the card."""
    says = "Cannot be approved: TikTok strikes this as unoriginal content - <one passage>."
    card = page._card(_clip(buttons=[], original=False, originality_says=says))
    assert 'class="orig no"' in card
    assert "unoriginal content" in card
    assert "<one passage>" not in card


def test_an_original_clip_says_so_quietly() -> None:
    card = page._card(_clip(original=True, originality_says="Original enough to approve"))
    assert 'class="orig ok"' in card
