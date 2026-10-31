"""The clip queue as a page, where a video can actually be watched.

**The one thing a browser does that the phone could not.** A clip card on
Telegram *uploads* the file, because Telegram's servers cannot fetch a bucket
that listens on loopback - which works, and moves the whole video over the wire
before the operator has decided whether to look at it. The operator's browser
is on this machine, so it fetches the presigned link itself: plays it inline,
scrubs it, pauses on the frame that looks wrong. Judging a montage is watching
it, and this is the surface that lets you.

**The decisions are the same decisions.** Approve, reject, and the four
rejection prompts are :class:`~cros.control.service.ControlPlane` actions,
minted per clip by ``present_clip`` and pressed back through ``/board/press``.
This module renders; it decides nothing, exactly as :mod:`cros.api.board` does
for campaigns, and it shares that module's palette so the two pages read as one
system.

**What the edit did is on the card.** The size and the shape of a file say
nothing about whether silence was cut out of the middle of a sentence or the
crop moved - both are visible in the video and were visible nowhere else. The
clip view carries them as notes and they are printed beside the player, where
somebody about to approve a montage can check the claim against the frames.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse

from cros import __version__
from cros.api.board import _BASE_CSS, _NAV_CSS, TOKEN_HEADER, _e, _nav, board_token, clip_queue

router = APIRouter(tags=["board"])


def _card(clip: dict[str, Any]) -> str:
    """One clip: what it is, what the edit did to it, and the video itself."""
    notes = "".join(f"<li>{_e(note)}</li>" for note in clip.get("edit_notes") or ())
    notes_block = f'<ul class="notes">{notes}</ul>' if notes else ""
    hook = (
        f'<p class="hook">&ldquo;{_e(clip["hook_card"])}&rdquo;</p>'
        if clip.get("hook_card")
        else ""
    )
    facts = " &middot; ".join(
        part
        for part in (
            _e(clip.get("content_type") or ""),
            _e(clip.get("template") or ""),
            f"{clip['duration_s']:.1f}s" if clip.get("duration_s") else "",
            _e(clip.get("frame") or ""),
        )
        if part
    )

    if clip.get("media"):
        video = f'<video controls preload="metadata" playsinline src="{_e(clip["media"])}"></video>'
    else:
        # Said on the card's face, never implied. An operator asked to approve
        # a clip they have not been shown is the one thing this must not do
        # quietly - and the cause is nearly always the object store rather than
        # the clip, so the sentence names both possibilities.
        video = (
            '<p class="novideo">There is no playable file for this clip &mdash; '
            "the object store is unreachable, or the render produced nothing. "
            "Nothing below has been watched.</p>"
        )

    return f"""<article class="clip" data-id="{_e(clip["clip_id"])}">
  <div class="film">{video}</div>
  <div class="about">
    <h2>{_e(clip.get("campaign_title") or "No campaign")}</h2>
    <p class="facts">{facts}</p>
    {hook}
    {notes_block}
    {_originality(clip)}
    <pre class="card-text">{_e(clip.get("card") or "")}</pre>
    <div class="acts">{_buttons(clip)}</div>
    <span class="msg" role="status"></span>
  </div>
</article>"""


def _originality(clip: dict[str, Any]) -> str:
    """The originality verdict, above the buttons it decides.

    Approve is absent from a clip that failed it, and an absent button with no
    sentence is the shape of a dead page - so the reason is always printed.
    """
    says = clip.get("originality_says")
    if not says:
        return ""
    tone = "orig ok" if clip.get("original") else "orig no"
    return f'<p class="{tone}">{_e(says)}</p>'


def _tone(label: str) -> str:
    """``go`` for the approval, ``go no`` for a refusal - colour only.

    The rejection labels start with a cross ("✗ Bad cut"); on 2026-10-22 every
    button here was drawn white on white because the colour it named,
    ``--paper``, had left the palette. Approval and refusal also looked alike,
    which on a decision nobody can undo is the wrong thing to make easy.
    """
    stripped = label.strip()
    return "go no" if stripped.startswith("✗") or stripped.lower().startswith("reject") else "go"


def _buttons(clip: dict[str, Any]) -> str:
    return "".join(
        f'<button class="{_tone(button["label"])}" data-action="{_e(button["action_id"])}">'
        f"{_e(button['label'])}</button>"
        for button in clip.get("buttons") or ()
    )


@router.get("/clips", response_class=HTMLResponse)
def clips_page(limit: int = Query(8, ge=1, le=25), offset: int = Query(0, ge=0)) -> HTMLResponse:
    """The queue, capped. A page of eight videos is already a lot to load."""
    return HTMLResponse(_page(clip_queue(limit=limit, offset=offset)))


def _page(data: dict[str, Any]) -> str:
    total = int(data.get("total", 0))
    cards = "".join(_card(clip) for clip in data.get("clips") or ()) or (
        '<p class="empty">No clip is waiting to be watched. They arrive here after QC, '
        "which is after a cut.</p>"
    )
    headline = (
        f"{total:,} clip{'' if total == 1 else 's'} to watch" if total else "Nothing to watch"
    )
    more = (
        f'<a class="more" href="/clips?offset={data["next_offset"]}">Next &rarr;</a>'
        if data.get("next_offset") is not None
        else ""
    )

    return f"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CROS &mdash; clips</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Archivo:wght@400;500;600&amp;family=Newsreader:opsz,wght@6..72,300;6..72,400&amp;display=swap">
<style>
{_BASE_CSS}{_NAV_CSS}
  .sheet{{
    max-width:86rem;margin:2.5rem auto;padding:2rem 3rem 4rem;
    background:rgba(15,15,20,0.65);
    backdrop-filter:blur(24px);-webkit-backdrop-filter:blur(24px);
    border-radius:24px;border:1px solid rgba(255,255,255,0.06);
    box-shadow:0 25px 50px -12px rgba(0,0,0,0.5),inset 0 1px 0 rgba(255,255,255,0.1);
  }}
  header.top{{
    display:flex;flex-wrap:wrap;gap:.6rem 1.5rem;align-items:baseline;
    position:sticky;top:0;z-index:5;margin:0 -3rem 1.6rem;padding:1.6rem 3rem 1rem;
    background:color-mix(in srgb, rgba(15,15,20,0.85) 90%, transparent);
    backdrop-filter:blur(16px);-webkit-backdrop-filter:blur(16px);
    border-bottom:1px solid rgba(255,255,255,0.1);
  }}
  header.top h1{{margin:0;font-size:1.8rem;font-weight:600;letter-spacing:-.02em;color:var(--ink);}}
  nav.cros{{padding-top:1.4rem}}
  .clip{{
    display:grid;gap:1.5rem;grid-template-columns:minmax(12rem,20rem) 1fr;
    background:rgba(20,20,25,0.4);border:1px solid rgba(255,255,255,0.06);
    border-radius:1rem;padding:1.5rem;margin-bottom:1.5rem;
    transition:transform .2s,box-shadow .2s;
    box-shadow:0 10px 30px -10px rgba(0,0,0,0.5);
  }}
  .clip:hover{{
    transform:translateY(-2px);box-shadow:0 15px 40px -10px rgba(0,0,0,0.6);
    border-color:rgba(255,255,255,0.1);
  }}
  @media (max-width:52rem){{ .clip{{grid-template-columns:1fr}} }}
  .film video{{width:100%;border-radius:.35rem;background:#000;aspect-ratio:9/16;
    object-fit:contain}}
  .novideo{{color:var(--faint);font-size:.85rem;font-style:italic;margin:0}}
  .about{{display:flex;flex-direction:column;gap:.55rem;min-width:0}}
  .about h2{{margin:0;font-size:1.05rem;font-weight:500}}
  .facts{{margin:0;color:var(--faint);font-size:.8rem}}
  .hook{{margin:0;font-family:Newsreader,Georgia,serif;font-size:1.15rem}}
  .notes{{margin:0;padding-left:1.1rem;color:var(--soft);font-size:.82rem}}
  .orig{{margin:0;padding:.45rem .65rem;border-radius:.4rem;font-size:.82rem}}
  .orig.ok{{background:var(--calmbg);color:var(--calm)}}
  .orig.no{{background:var(--badbg);color:var(--bad);font-weight:500}}
  .card-text{{margin:0;white-space:pre-wrap;font:400 .8rem/1.45 Archivo,sans-serif;
    color:var(--soft);max-height:11rem;overflow:auto}}
  .acts{{display:flex;flex-wrap:wrap;gap:.35rem;margin-top:auto}}
  .acts button,.about input{{
    border:1px solid var(--rule);border-radius:.5rem;background:var(--field);
    color:var(--ink);font:inherit;font-size:.85rem;padding:.4rem .85rem;
    cursor:pointer;transition:all .15s;
  }}
  .acts button:hover,.about input:hover{{
    border-color:var(--soft);transform:translateY(-1px);
    box-shadow:0 4px 12px rgba(0,0,0,0.15);
  }}
  .acts button.go{{background:var(--accent);color:#04121c;border-color:var(--accent);
    font-weight:600}}
  .acts button.go.no{{background:transparent;color:var(--bad);border-color:var(--bad);
    font-weight:500}}
  .acts button.go.no:hover{{background:var(--badbg)}}
  .msg{{font-size:.78rem;color:var(--soft)}}
  .empty{{color:var(--faint);padding:2rem 0}}
  .more{{display:inline-block;margin:1rem 0 0;color:var(--soft)}}
  .foot{{margin-top:3rem;padding-top:1rem;border-top:1px solid var(--hair);
    color:var(--faint);font-size:.78rem}}
</style>
</head><body>
<div class="sheet">
  {_nav("/clips", ("/board/clips", "clips.json"))}
  <header class="top">
    <h1>{_e(headline)}</h1>
  </header>
  {cards}
  {more}
  <p class="foot">
    Approving a clip here is the decision the phone makes, through the same control
    plane &middot; the video is fetched from the object store by this browser and
    uploaded nowhere &middot; CROS {_e(__version__)}
  </p>
</div>
<script>
const TOKEN = {json.dumps(board_token())};

async function call(url, body) {{
  const res = await fetch(url, {{
    method:'POST',
    headers:{{'Content-Type':'application/json','{TOKEN_HEADER}':TOKEN}},
    body: JSON.stringify(body)
  }});
  const data = await res.json().catch(() => ({{}}));
  if (!res.ok) throw new Error(data.detail || res.statusText);
  return data;
}}

function say(clip, text) {{ clip.querySelector('.msg').textContent = text || ''; }}
function buttons(clip) {{ return clip.querySelectorAll('.acts button'); }}

function ask(clip, question) {{
  const acts = clip.querySelector('.acts');
  acts.innerHTML = '';
  const input = document.createElement('input');
  input.placeholder = question.placeholder || 'your answer';
  const send = document.createElement('button');
  send.className = 'go';
  send.textContent = 'Answer';
  send.onclick = async () => {{
    send.disabled = true;
    try {{
      const out = await call('/board/answer', {{
        chat_id: question.chat_id, message_id: question.message_id, text: input.value
      }});
      say(clip, out.message + ' Reload to see the queue as it now stands.');
    }} catch (err) {{ send.disabled = false; say(clip, String(err.message || err)); }}
  }};
  input.onkeydown = (e) => {{ if (e.key === 'Enter') send.click(); }};
  say(clip, question.text);
  acts.append(input, send);
  input.focus();
}}

document.querySelectorAll('.acts button').forEach(btn => {{
  btn.onclick = async () => {{
    const clip = btn.closest('.clip');
    buttons(clip).forEach(b => b.disabled = true);
    try {{
      const out = await call('/board/press', {{action_id: btn.dataset.action}});
      say(clip, out.message);
      if (out.question) {{ ask(clip, out.question); return; }}
      if (out.applied) {{ clip.style.opacity = .45; }}
      else {{ buttons(clip).forEach(b => b.disabled = false); }}
    }} catch (err) {{
      say(clip, String(err.message || err));
      buttons(clip).forEach(b => b.disabled = false);
    }}
  }};
}});
</script>
</body></html>"""
