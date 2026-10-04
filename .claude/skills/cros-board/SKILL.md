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

## Five pages, one bar

`NAV_PAGES` in `board.py` is the whole operator surface and the bar is drawn by
`_nav` on every page, in pipeline order: **Board** (decide a campaign),
**Montage** (`api/montage.py` - footage to clips), **Clips** (watch and decide
one), **Earnings**, **Accounts**. Adding a page means adding it to `NAV_PAGES`
*and* to `_rendered()` in `tests/unit/test_board_page.py`, which is what holds
every page to the one-bar rule. `_WORDMARK` beside `NAV_PAGES` is the one place
`LILK'S CLIPPING` is spelled.

## A button must not queue a refusal

The complaint that produced the montage page on 2026-10-02 was *"approve et
rejected ne font rien ne cree pas"*, and the lesson generalises: **a press that
dispatches a task the worker will refuse is indistinguishable, on screen, from a
dead button.** Two ways a state table lies about that, both live:

- **a row the planner would refuse.** An asset stays at `INDEXED` after its
  first clip - there is no "indexed and cut" - so a table keyed on state offers
  "Cut it into clips" for ever. `montage._cut_refusal` asks
  `clip_tasks.cut_plan_for`, the same function the worker asks, and prints its
  refusal. Never write a second predicate beside a planner; call the planner.
- **a provider the image does not have.** `[transcription]` is left out of the
  image on purpose (`docker/Dockerfile`: it runs on the host, where the GPU is),
  so "Transcribe it" would be refused by a provider never meant to be there.
  `montage._can_transcribe` answers it, and the card names the host command and
  the asset id instead.

`montage._refusal` is the one place that answers "would this asset's next step
refuse", and both the page and `POST /montage/step` go through it - the route
re-asks, because a tab can be a day old.

**And a slow press needs to look like one.** A campaign gate walk is ~25
minutes of local `llama3.1`, and the board used to show nothing at all while it
ran - the same neutral pill as a campaign nobody had opened, plus `buttons:
[]`. That is why the press looked dead. Built on 2026-10-03:

- `_GATE_STEPS` names the five walking states and what each is doing, and is
  read twice rather than listed twice - it feeds `STATE_WORDS` (the pill's
  word) and `_walk` (the card line and the JSON).
- `_walk` is the one answer to "is work running here, which step, since when",
  and the panel prints its `says` rather than composing a sentence from `state`
  and `last_update`. **This page has one renderer.** Every figure on a card is
  server-rendered for that reason; the walk is not where a second one starts.
- `running` is on every row of `board.json`, not only the opened card: a script
  reading the board is the reader most likely to mistake a walk for a stall.
- **The open card re-asks for itself every 20s while a walk runs.** `busy()`
  refuses to reload the board over an open panel on purpose - one can hold a
  half-typed clearance reason - and that is exactly the position a press
  creates. The timer is cleared on every path that replaces the panel, and it
  is **not armed over a closed panel**: `draw` un-hides at the top, so a timer
  armed by a fetch that resolved after a Close would reopen the card by itself.

Every `CampaignState` is classified by name in
`test_every_state_is_classified_so_a_new_gate_cannot_be_silently_neutral`, so a
sixth gate state cannot inherit the neutral pill by default - it fails the test
until somebody chooses its look.

## Three figures, never one

Built 2026-10-04. `_decision_cell` draws SCORE, CONFIDENCE and RULE COVERAGE,
each labelled, above the materials link. The operator asked for that distinction
to be *extrêmement claire*: `79/85/100%` and `73/73/0%` are two different
situations - a campaign worth doing, and a campaign whose rules nobody opened -
and one number has to choose which question it answers and answers the other
wrongly.

- **Coverage is binary and prints as a figure *and* a sentence.** 0 and 100 are
  its only values, because two of three documents read is not two thirds of the
  rules when the unread one says *only creators located in Mexico*. The
  percentage stays because it is what the dry run, `board.json` and the operator
  all name it by; the sentence stops a bare `0%` implying a third value exists.
- **The recommendation is worded, not spelled.** `_ADVICE_WORDS` says "not
  approvable yet", because `REVIEW` beside a `REVIEW_REQUIRED` pill says nothing
  twice. Every `Recommendation` is asserted against that table.
- **A verdict with no reason after it is the shape of a dead button** - the same
  defect as the empty button row. The blocker's own sentence is printed, REJECT
  ahead of REVIEW, and the rest are counted. `Blocker.detail` is therefore
  operator-facing text: it used to read *Economic factor no_eligible_accounts
  fired.* and now carries the factor's label.
- **`row.decision` is `None` for a campaign with no spec**, and the card draws
  nothing - not a block of anchors, which would read as a verdict on a brief
  nobody opened.
- **One assembly.** `infrastructure/postgres/decisions.py` builds the
  `ScoreCard`, and `scripts/score_dryrun.py` calls the same function. Two
  assemblies is how a terminal and a screen start disagreeing - which they did,
  on the five campaigns with a stored economic score, until the dry run stopped
  estimating unconditionally.
- The page costs ~340ms for 60 scored cards; `/board/pulse` is unchanged at ~6ms
  because it scores nothing, which is the whole reason it exists.

**RULE COVERAGE needs the table, not just the detector.** `external_rules.detector`
re-derives REFERENCED from the brief for free on every read; only
`campaign_external_rulesets` remembers that something was *read*.
`external_rules.merge` folds them - the detector owns the description, the table
owns the state - and it may never drop a ruleset, because that would take
coverage from 0 to 100 on the strength of a scrape.

## Card and panel are rendered in two different places

- **The card** is server-rendered Python f-strings (`_card`, `_materials`,
  `_chips`, `_rate_cell`, `_decision_cell`, ...). Everything interpolated goes
  through `_e()`.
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
