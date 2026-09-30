---
name: cros-board
description: The operator's dashboard - what belongs on it, what must never come back, and how the board page is built. Use before editing src/cros/api/board.py, adding any operator-facing feature or notification, or changing what a campaign card shows or offers. Encodes three standing instructions the operator has had to repeat, and the split between server-rendered card and client-rendered panel.
---

# The board

`src/cros/api/board.py` serves the dashboard on `127.0.0.1:8000/board`. It is a
rendering of decisions the control plane already produced; it decides nothing
itself.

## Three standing instructions

**1. The dashboard is the whole operator interface.** Telegram was deleted on
2026-09-29 after being asked for repeatedly - *"je t ai dit 100 fois oublie le
telephone je veux tout ce passe dans le dashboard"*. There is no `cros-control`
and no phone. **Never propose a Telegram, bot, or phone path for an
operator-facing feature, and never list one as an open option.** Comments and
docstrings that still mention "the phone" are stale text, not a surviving
feature.

**2. The card offers Approve and Reject, and nothing else.** Asked for on
2026-09-25 - *"je veux seulement ces deux la pas d'autre chose"* - and a third
button ("Read the brief", which dispatched a parse) was still there on the
29th. The panel draws `data.buttons` from the control plane and invents
nothing. If a campaign needs an action the control plane does not offer, that
belongs in the control plane, not as a button the page makes up.

**3. The materials link sits in the card body, above "What the site said".**
Approving is a claim to have read what the campaign asks for, and what it asks
for is behind that link, so it is readable without opening anything. It was
briefly drawn in the panel over the buttons as well; that put the same link on
screen twice and was removed. One copy, in the card.

## Card and panel are rendered in two different places

- **The card** is server-rendered Python f-strings (`_card`, `_materials`,
  `_chips`, `_rate_cell`, ...). Everything interpolated goes through `_e()`.
- **The panel** is built by the page's own JavaScript in `render()`, from the
  JSON at `GET /board/campaign/{id}`. It is inside an f-string, so every JS
  brace is doubled: `{{` and `}}`.

This split decides where a test can live:

- placement and escaping → `tests/unit/test_board_page.py`, which reads the
  markup with no database
- the payload contract and every route → `tests/integration/test_board.py`,
  which needs PostgreSQL

A test cannot see the panel's DOM. Assert the payload it is drawn from.

## Escaping is not optional

Every string on the page came off somebody else's web page. Titles, labels and
URLs are all hostile input:

- text through `_e()`
- in JavaScript, `href` assigned as a property, never interpolated into markup
- outbound links get `target="_blank"` and `rel="noopener noreferrer"`

There are tests for a title that tries to close the `<h2>`, a listing label
carrying an `<img onerror>`, and a URL trying to break out of its attribute.
Keep them passing.

## Words the operator reads

The card's wording has been corrected more than once and the corrections are
load-bearing:

- an absent rate is **words, never a zero** - "nobody has read this brief yet"
  and "no rate stated in the brief" are opposite facts and only one is a reason
  to skip
- `unparsed_clauses` renders as "*n* extra clauses to read", never "not
  understood" - see the `cros-llm` skill
- one waiting campaign is not "campaigns"

## After changing the page

`api` bakes its source into the image, so the served board is not your working
tree. Rebuild it alone and verify against the served page, not the build log:

```bash
docker compose up -d --build --no-deps api
curl -s http://127.0.0.1:8000/board | grep -c 'class="mats"'
```

See `cros-stack`.
