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
from cros.api.board import _BASE_CSS, TOKEN_HEADER, _e, board_token, clip_queue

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
    <pre class="card-text">{_e(clip.get("card") or "")}</pre>
    <div class="acts">{_buttons(clip)}</div>
    <span class="msg" role="status"></span>
  </div>
</article>"""


def _buttons(clip: dict[str, Any]) -> str:
    return "".join(
        f'<button class="go" data-action="{_e(button["action_id"])}">{_e(button["label"])}</button>'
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
{_BASE_CSS}
  .sheet{{max-width:64rem;margin:0 auto;padding:2.2rem 1.25rem 5rem}}
  header.top{{display:flex;flex-wrap:wrap;gap:.6rem 1.5rem;align-items:baseline;
    border-bottom:2px solid var(--ink);padding-bottom:1rem;margin-bottom:1.6rem}}
  header.top h1{{font-family:Newsreader,Georgia,serif;font-weight:300;letter-spacing:-.02em;
    font-size:clamp(1.7rem,4.5vw,2.6rem);margin:0}}
  header.top nav{{margin-left:auto;display:flex;gap:1rem;font-size:.85rem}}
  header.top nav a{{color:var(--soft);text-decoration:none}}
  header.top nav a:hover{{color:var(--ink)}}
  .clip{{
    display:grid;gap:1.2rem;grid-template-columns:minmax(12rem,20rem) 1fr;
    background:var(--field);border:1px solid var(--hair);border-radius:.5rem;
    padding:1rem;margin-bottom:1rem;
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
  .card-text{{margin:0;white-space:pre-wrap;font:400 .8rem/1.45 Archivo,sans-serif;
    color:var(--soft);max-height:11rem;overflow:auto}}
  .acts{{display:flex;flex-wrap:wrap;gap:.35rem;margin-top:auto}}
  .acts button,.about input{{
    border:1px solid var(--rule);border-radius:.3rem;background:var(--paper);color:var(--ink);
    font:inherit;font-size:.82rem;padding:.3rem .7rem;cursor:pointer;
  }}
  .acts button.go{{background:var(--ink);color:var(--paper);border-color:var(--ink)}}
  .msg{{font-size:.78rem;color:var(--soft)}}
  .empty{{color:var(--faint);padding:2rem 0}}
  .more{{display:inline-block;margin:1rem 0 0;color:var(--soft)}}
  .foot{{margin-top:3rem;padding-top:1rem;border-top:1px solid var(--hair);
    color:var(--faint);font-size:.78rem}}
</style>
</head><body>
<div class="sheet">
  <header class="top">
    <h1>{_e(headline)}</h1>
    <nav>
      <a href="/board">Campaigns</a>
      <a href="/dashboard">Money</a>
      <a href="/board/clips">JSON</a>
    </nav>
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
