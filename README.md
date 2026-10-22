# Content Rewards OS (CROS)

A personal decision-and-execution engine for content-reward campaigns
(clipping and AI UGC), built for a single operator.

CROS answers one question continuously:

> **What is the best use of my next hour?**

It discovers opportunities through authorised means, filters them ethically,
legally and by operational risk, scores them economically, prepares content,
and **asks a human before every irreversible action**.

---

## What CROS is not

CROS is **not a scraper and not a bot**. It does not bypass CAPTCHAs or
anti-bot protection, does not drive a headless browser to impersonate a user,
does not create or buy accounts, does not falsify metrics, and does not use
private or unauthorised APIs.

Where no authorised path exists, the system stops and says so. That outcome has
a name in the code — `PublishMode.UNSUPPORTED` — and it is a normal result, not
a failure to route around.

**Priority order whenever values conflict:**

```
1. Ethical safety
2. Platform compliance
3. Account safety
4. System integrity
5. Expected profit
```

Profit never justifies a forbidden or dangerous action.

---

## Where it stands today (2026-10-22)

The sections below are the project's history and still true as history; this
block is the present tense, and it wins where they disagree.

- **The operator surface is the web dashboard** at `http://127.0.0.1:8000`:
  Board, Montage, Clips, Earnings, Accounts. Telegram was deleted on
  2026-09-29; every "phone" and "Telegram" below means the board today.
- **The only model is local and free**: `llama3.1` through ollama, plus
  faster-whisper on the host. The paid Anthropic provider was deleted from the
  code on 2026-10-05 and its extra from the package on 2026-10-22.
- **Discovery, parsing and the gates run unattended** under the sweeper
  (`CROS_SWEEPER_ENABLED=true`, one campaign per ten-minute tick).
- **No campaign has ever reached `APPROVE`.** `SPEC_INCOMPLETE` fires on any
  unmapped clause and every brief has one; whether that may ever be approvable
  is the operator's decision, not a defect.
- **Revenue so far: none.** 3 YouTube posts, 0 submissions, 0 payouts.
- Day-to-day state and the open questions live in `NEXT_SESSION.md`.
- **Friends can run their own station**: `docs/INSTALL_AMI.md` (French) and
  `scripts/install_station.ps1`. Each station is a whole CROS with its own
  accounts; the shared campaign feed and the boss view are the next steps.

## Status: the loop is closed, and it has been round once for real

On 2026-08-25 a brief went in and a video came out, with no human step in
the upload itself: parsed by the real model, gated, scored `VIABLE`,
approved, cut from a real recording, captioned, QC'd, watched, and
**uploaded to YouTube by CROS** - private, because a private video earns
nothing and that is the safe default to prove a pipeline with. Then
measured at zero views and reconciled to nothing owed, which is the true
answer for a private video and the point of recording it.

The campaign was a test fixture: its economics are invented and nothing
here says the machine can earn. What is proven is that the machine runs.


| Milestone | Scope | Status |
|---|---|---|
| **M0** | Repo, Docker, DB + migrations, state machines, audit log, ports + fakes, kill switch, security, backup/restore, tests | ✅ **done** |
| **M1** | Parser, RulesSpec, ethical policy, EthicalGate, LegalGate, RiskGate, eligibility, pipeline tasks | ✅ **done** |
| **M2** | EconomicEngine, cost model, break-even, saturation, capacity, ranking, scoring CLI | ✅ **done** |
| **M5** | Control plane (Telegram until 2026-09-29, now the web board), action vocabulary, one-shot tokens, pipeline orchestration *(moved ahead of M3/M4 — see below)* | ✅ **done** |
| **M3** | Asset ingestion, SSRF-pinned fetcher, local faster-whisper transcription, moment detection, indexing, asset CLI | ✅ **done** |
| **M4** | Templates, content types A–D, render planner, FFmpeg, QC, clip CLI | ✅ **done** — an opening hook card was added 2026-09-01 |
| **M6** | Publisher adapters, assisted mode, idempotent publication | ✅ **done for YouTube** — a real clip was uploaded automatically; TikTok and Instagram stay assisted, blocked on their own access |
| **M7** | Metrics, submissions, payouts, reconciliation, disputes, quarantine | ✅ **done** — every number is entered by a person; automatic collectors need the same platform access M6's adapters do |
| M8 | Prediction tracking, calibration, exploration, allocation optimisation | ⬜ |

**M5 ran before M3/M4** because a campaign reached `RECOMMENDED` and stopped
there waiting for a human, and the only way to see it was a CLI. It is now the
operator interface, and the CLI is the fallback rather than the way in.

### What "finished" means

The milestone table says when the *code* is done. This says when the *system*
is, and they are not the same sentence:

> A brief arrives by email or in a Drive folder, is parsed, scored and gated;
> the clips it justifies
> are cut and approved from a phone; the approved ones are published; and the
> views and the money that come back are recorded and reconciled against what
> CROS predicted — with no number anywhere in the system that CROS invented.

**Every clause of that is now built.** M7 closed the last one: what a post got,
what the campaign credited, what it accepted and what it paid are recorded, and
reconciliation compares them against what the brief's own terms owe. Expected
value stops being `UNKNOWN` as soon as there are mature observations to compute
it from — not because the engine changed, but because the input it has refused
to invent since M2 finally exists.

What that leaves is not a missing capability but a missing *history*: the
median it computes is only as good as the posts behind it, and today there are
none. The system is finished; the record it reasons from starts the day you
publish the first clip.

M8 is the optional tail — calibration has nothing to calibrate until M7 has
months of history.

### What is left, and who it is waiting on

Four things wait on the operator rather than on code, and they gate more than
they look like they do:

| Thing | What it unblocks |
|---|---|
| ~~`CROS_ANTHROPIC_API_KEY`~~ | **Removed 2026-10-05**, with the paid provider; parsing is the local pattern parser and ollama. History: supplied 2026-08-25. Briefs are parsed for real, the prices are measured rather than estimated, and the container image installs the SDK — before that it did not, so a containerised CROS started, wired publishing, and then refused every brief. |
| ~~One real channel, with real KPIs, declared `HEALTHY`~~ | **Done 2026-08-25**: a YouTube channel, read from the live API rather than typed in. Eligibility decides against something real. |
| TikTok / Instagram developer access (Q2, Q4) | Their automatic adapters only. YouTube needed no audit and is done. **Staying assisted forever is a legitimate answer** — nothing else in the system depends on the automatic path existing. |
| ~~Rotating the Telegram bot token~~ | **Moot 2026-09-29**: Telegram was removed and the token deleted from `.env`. Revoke it at BotFather if it was ever real — it authenticated as recently as 2026-08-24 and nothing here revokes it for you. |

Everything else needs nothing from outside:

1. ~~**M7**~~ — **done.** Metrics, submissions, payouts, reconciliation,
   disputes and quarantine all ship, and none of it needed a platform API: the
   operator records the views and the payout the same way they paste the post
   URL, and reconciliation is arithmetic over what was recorded. See step 9.
2. ~~**A publish card on Telegram, and a measurement card beside it**~~ —
   **done.** `/publish` and `/posts`. The two values a keyboard cannot carry are
   asked as a question and answered with a reply; see "the two decisions a
   button cannot carry" below. **Every decision in CROS is now makeable from a
   phone.**
3. ~~**Per-campaign risk context**~~ — **done.** The gate now reads the accounts
   table for the campaign in front of it, so "no channel on a permitted
   platform" and "a quarantine where this would post" are factors it can raise.
4. ~~**Google Drive as a second `CampaignSource`**~~ — **done.** A folder the
   operator owns, polled read-only; `cros.cli.drive`. See "Two ingresses, two
   different ways of knowing who sent a brief" below. What is left in this line
   is *choosing* among several eligible channels, which is a scheduling question
   nothing tracks the data for.
5. ~~**The scheduled sweeper**~~ — **done 2026-08-25, and off by default.** See
   "Nothing moves unless somebody asks — unless you turn the sweeper on" below.
6. **M8**, once there is history: calibration, exploration, allocation
   optimisation. Nothing to do until the median has posts behind it.
7. ~~**Campaign discovery cannot be automatic**~~ — **the mechanism is built,
   2026-09-01, and it reads nothing.** The platforms' terms forbid automated
   reading of their pages "without our written consent", and that clause names
   what lifts it. `fetch_grants` records a consent somebody received — who
   granted it, when, where the reply can be read again, which paths it covers,
   and the rate and user-agent CROS undertook in return — and
   `ListingIngestSource` reads under it and refuses without it. **No grant is on
   file**, so discovery is manual exactly as before; what changed is that the
   day a platform says yes, the answer is a record rather than a rewrite. See
   `python -m cros.cli.discover --show`.

Two things are decided and not open: **TYPE E is out of scope**, and **earned
automation is deferred behind M7** and reshaped from a boolean into a scoped,
expiring, revocable grant.

### Clipping first: TYPE E is out of scope

**AI UGC (TYPE E) is deliberately not being built.** The decision is
economic before it is anything else:

| Type | Cost per clip | Against the $0.50 ceiling |
|---|---|---|
| A_DIRECT_CLIP | 0.011500 | 2% |
| B_CREATIVE_CLIP | 0.013500 | 3% |
| C_CAMPAIGN_SPECIFIC | 0.013500 | 3% |
| D_NO_MODIFICATION | 0.011500 | 2% |
| ~~E_AI_UGC~~ | ~~0.523750~~ | ~~105%~~ |

TYPE E is 38× the next most expensive type and the only one that breaches the
ceiling. Dropping it does not merely relieve the budget - it makes the per-clip
ceiling a backstop that never fires, and it removes the two provider choices
(voice, avatar) that nobody has made.

The recipe and `test_ai_ugc_does_not_fit_the_shipped_ceiling` **stay**. They are
now the record of why TYPE E is out, and that test fires the moment someone
raises the ceiling far enough to let it back in. The render planner refuses a
TYPE E template outright, saying the same thing in the same words.

**M0–M2 and M5 contain zero real provider integrations** other than Telegram
itself, which is the operator's own transport rather than a content or
publishing platform. Every external service sits
behind a port with an in-memory fake. This is deliberate: which platforms, which
LLM and which budgets apply are open questions, and inventing answers would
violate the project's own rules.

M1 and M2 are decision logic only, which is why they could be built before those
questions were answered: they run against the `LLMClient` and `BriefParser`
ports, so choosing a vendor later means writing one adapter, not revisiting a
gate.

### What M1 and M2 added

A campaign now walks the pipeline on its own, from ingestion to a
recommendation a human can act on:

```
DISCOVERED → DEDUPED → PARSED → ETHICAL_REVIEW → LEGAL_REVIEW
           → RISK_REVIEW → ELIGIBILITY_CHECK → SCORING → RECOMMENDED
```

Every step is a Celery task (`cros.infrastructure.workers.campaign_tasks`),
every transition is audited, and every refusal is terminal. `RECOMMENDED` waits
for a human — approving it is M5's job, and nothing in M2 approves anything.

The four gates answer **"may we?"**. The economic engine answers **"is it worth
it?"**, and it answers only the part of that question that is arithmetic:

```
cost per clip   = Σ (unit price × quantity)      from a versioned price table
break-even      = ceil(cost ÷ rate × 1000)       views for a clip to stop losing money
capacity        = accounts × posts/day × days    bounded by the daily budget
expected value  = UNKNOWN                         no post history exists yet
```

That last line is the design, not a gap. Expected value needs a views-per-post
forecast, and `metrics`/`posts`/`payouts` stay empty until M6/M7 — so every
score today reports EV as `UNKNOWN` with `NO_DATA` confidence and states the
break-even count instead. **Break-even is a threshold, never a prediction**;
every explanation the engine emits says so.

Scoring ends in one of three transitions, and the split between them is
deliberate:

| Verdict | State | Reached from |
|---|---|---|
| `VIABLE` | `RECOMMENDED` | the arithmetic works and no ceiling was hit |
| `NOT_WORTHWHILE` | `ABANDONED` | arithmetic on the **brief** — a rate below cost, a deadline already past |
| `UNSCOREABLE` | `REVIEW_REQUIRED` | anything else, including every ceiling in our own policy file |

`ABANDONED` is terminal, so it is reserved for conclusions no configuration
change could reverse. A campaign that broke *our* cost ceiling goes to a human,
who is allowed to raise the ceiling.

The cost model lives in `src/cros/core/policies/economic_policy.yaml` alongside
the ethical policy, under the same rules: prices are facts checkable against an
invoice, recipes are stated expectations, and every score records the
`policy_version` (plus a digest of the file) it was reached under. A missing
price is a refusal to score, never a free clip.

The moment detector's numbers live in
`src/cros/core/policies/content_policy.yaml`, under the same split: the clip
window and the score floor are thresholds you can check, and the six signal
weights are stated expectations — a claim about what makes a clip watchable, not
a measurement of what did. A wrong weight shifts every ranking in the same
direction and does so invisibly; what will eventually correct them is M7's
measurement of clips that were actually published.

The ethical policy lives in `src/cros/core/policies/ethical_policy.yaml`. It is
the deterministic first layer of the gate and it ships with a default set of
categories — edit the file and bump `policy_version` to change what CROS
refuses; no code changes. Verdicts record a digest of the file they were reached
under, so a forgotten version bump is still detectable.

### What M5 added

A campaign that stops for a human is now something a human can actually answer:

```
/waiting   everything blocked on you, and how long it has been
/queue     campaigns waiting on a decision, best first
/campaign <id>   one campaign in full, with its buttons
/clips     clips waiting to be watched
/publish   approved clips with no channel yet, and posts waiting to go up
/posts     live posts, the ones nobody has measured first
/accounts  the publishing channels, and what each cannot yet answer
/status    kill switch, and what is where
/sweep [days]    what the automation picked up by itself, per campaign,
           and whether it achieved anything. Defaults to a week.
/kill <reason> / /resume <reason>
```

**`/waiting` is the one that closes the loop, and it can arrive by itself.**
Every automatic path in CROS ends at a decision only the operator can take, and
nothing used to say so — twenty-one finished clips sat for a day and a half
while the phone stayed silent. "Every decision from a phone" was true of every
decision they *thought to ask about*, which is a weaker property than it
sounds.

```
30 thing(s) waiting for you:
- 8 campaign(s) to decide  (oldest 2d)  /queue
- 21 clip(s) to watch  (oldest 1d)  /clips
- 1 live post(s) nobody can watch  (oldest 1d)  /posts
```

The lines are in causal order, not priority order: a campaign nobody approved
produces no clips, and a clip nobody watched reaches no channel. Ranking them
would be CROS having an opinion about which of the operator's afternoons is
worth more, which is a judgement it does not have.

`CROS_NUDGE_ENABLED=true` makes it arrive without being asked, and it is **off
by default** for the third time and the strongest reason: the sweeper moves a
row and the metrics collector reads a counter, while this one puts a message in
front of a person.

**It never repeats itself.** The digest carries a fingerprint of what it says,
the last one sent is on file, and an identical one is dropped — because a
reminder that arrives every morning saying the same twenty-one clips is a
reminder that gets muted, and a muted channel is worse than no channel, since
the operator believes they would have been told. What stops that turning into
"said once, then silence" is that the days waited are part of what it says: an
untouched backlog changes when `2d` becomes `3d`, so the reminder escalates by
itself, at most once a day, without ever repeating a sentence.

**Removed 2026-09-29 with the transport it was written for.** The digest, the
announcer and the per-campaign alert were all push, and push went with the
phone. The section is kept because the reasoning is the specification for
building it again on the board: what is true now lives in
`cros.core.attention`, which `/dashboard` already reads, and the rules that
made it usable — never repeat a sentence, escalate by ageing rather than by
repeating, send to whoever may command it and nobody else — are the hard part
and are unchanged by the change of transport.

`/sweep` is the only read-only command here that carries no buttons, and that is
deliberate: the decision it informs — whether to leave the sweeper running, and
on what — is taken with `CROS_SWEEPER_ENABLED` and a restart, not with a press.

**A new command is not live until the container is rebuilt.** The source is baked
into the image, so the poll loop keeps answering `Unknown command` from whatever
code it started with — which is how `/sweep` was added, committed, tested green
and still missing on the phone twenty minutes later. It is the deploy-shaped
member of the family the wiring section describes: the code is right, and the
process running is not the one that has it.

```bash
docker compose build control && docker compose up -d control
```

**The button is not the decision.** Telegram `callback_data` is unsigned,
replayable and capped at 64 bytes, so it carries nothing but a row id. Which
entity, which action, and which state the entity must still be in all live in
`telegram_actions`, where they are checked and consumed atomically. Nothing an
operator's phone sends can name a target state, so nothing it sends can invent
a transition.

The vocabulary of what a human may do is data, in `cros/core/control/actions.py`,
not code in the Telegram adapter — one row per button, each naming the state it
is valid from, where it moves the campaign, and the audit event it writes. A
unit test walks every row and asserts the transition is legal in the state
machine, so an action wired to a state the machine forbids fails a test rather
than an operator's approval at 2am.

Three properties are enforced rather than intended:

| Property | How |
|---|---|
| A press happens at most once | `UPDATE … WHERE consumed_at IS NULL`; double-click, replay and stale scrollback are one mechanism |
| A stale button refuses | the state the button was *rendered* against is passed as `expected_from` |
| A human cannot upgrade uncertainty into approval | no action leads from `REVIEW_REQUIRED` past the gates — only back to one, or out |

An unlisted Telegram user gets no reply at all and the attempt is audited; an
empty allowlist authorises nobody, so an unconfigured control plane is closed
rather than open. The kill switch is checked for anything that moves a campaign
*forward*, and never for the actions that park or discard one.

**A refusal that names the fix.** A campaign no account qualifies for used to
end at the terminal `NOT_ELIGIBLE` — true, and a dead end with no card and no
button. The eligibility gate now also computes a *remedy*, and a campaign whose
remedy is a bounded job an operator can finish is parked instead:

```
This campaign requires a new dedicated channel. Please create one, link it to
the system, and press [RE-EVALUATE] to continue.
Link one with:  python -m cros.cli.accounts --add
Platform: tiktok; Niche: cooking
```

The remedy is derived from **the brief**, never from the rejection codes — the
gate reports one failure per account, so a remedy inferred from what is visible
would send somebody to build a channel that fails the same brief for a reason
nobody mentioned. The question asked instead is whether a channel created today
would satisfy the brief at all: platform, niche, country, language and a
follower *ceiling* are picked at creation, while a follower minimum, an age
minimum or an engagement rate are not, and one of those makes the answer no. A
brief needing history therefore still reaches `NOT_ELIGIBLE`, because "grow an
account to 50,000 followers" is a wait rather than a job.

`[RE-EVALUATE]` re-enters at `ETHICAL_REVIEW`, not at the gate that refused:
re-entering at `ELIGIBILITY_CHECK` would reach the economic engine without
passing the ethical, legal and risk gates. It is offered only to campaigns whose
stored remedy calls for it, and it supersedes the general "Re-run gates" button
rather than appearing beside it.

**The two decisions a button cannot carry.** Every other decision in CROS moved
to the phone by being a button. Two could not: confirming a publication needs
the URL the post went live at, and an observation needs a view count, and a
keyboard has no way to carry either. (The four canned clip rejections worked
because a rejection has categories; a link and a number have none.)

So a card can now ask instead of offering. Pressing `[✓ It is up - I have the
link]` sends a question with Telegram's `force_reply`, which aims the operator's
keyboard at that message; the answer comes back attached to it, and the pending
question is found by the message id it was asked in. Nothing has to remember
what the chat was last talking about — the conversation state that would be, is
the state there is no good way to keep right.

The safety properties are the button's, kept rather than re-argued:

| Property | How |
|---|---|
| The reply is a *value*, never a decision | the stored token names the action, the entity and the state; the message supplies one field of one declared kind |
| An answer happens at most once | the same `UPDATE … WHERE consumed_at IS NULL` claim a button uses |
| A stale answer refuses | the state the question was *asked* against is checked when it lands |
| **A typo is not an answer** | the value is parsed *before* the token is claimed, so a mistyped number costs a sentence and the question stays live |

The last row is the one place this deliberately differs from a button: pressing
the wrong button is a decision and spends the card; mistyping a number is not.

And one refusal is worth stating on its own, because it looks like unhelpfulness
and is not:

```
12.3K is the rounded figure the post shows, not a count.
Open the analytics view for the exact number. CROS will not round it back up -
a guessed view count is a number nobody measured.
```

Expanding `12.3K` to 12,300 would put up to fifty views nobody measured into the
exact table M7 exists to keep honest, and every median computed from it
afterwards would inherit them.

**Choosing a channel is still a button**, because it is a choice from a closed
set already in the database: `/publish` renders one button per channel that may
actually be published as, and the account travels in the token's payload rather
than in anything the phone sends. A channel at `UNKNOWN` health gets no button
and the card says why, rather than offering something `prepare_publication`
would refuse.

M5 also closed the gap that made its own buttons hollow: `workers/pipeline.py`
walks a campaign through whatever steps its state calls for and stops at the
interesting states — a terminal outcome, or a place where a human is owed a
decision. It is not a scheduler, and when it was written nothing called it on a
timer: it ran because a human pressed a button, which was then the only reason
anything in CROS moved. That last clause stopped being true on 2026-09-25 — the
sweeper calls this same walk on a timer now, on a deployment whose model is
free. What has not changed is where it stops, because it is the same walk.

### The board — the operator's whole interface

One message per campaign is the right shape for news and the wrong shape for a
market: judging fifty-plus campaigns at once means comparing them, which a chat
scrollback cannot do. `/board`, served by the `api` container on
`127.0.0.1:8000`, is every campaign at once — rate, payout model, platforms,
pool, minimum views, source, state, and what the listing itself claimed under a
disclosure — with six buckets (open, needs you, unread, live, closed, all) and
a title/advertiser search. `/clips` is the same idea one page on: the clip
queue with each video playable in place. `/board.json` and `/board/clips` serve
the same data to anything that is not a browser.

**It decides nothing.** `api/board.py` is a transport in front of the same
`ControlPlane`, not a second one: every button the page draws is minted by
`present()`, spent by the same one-shot token, refused by the same kill switch,
audited into the same `events` table as a Telegram press. The page's text and
the phone's card are the same string for that reason.

- **`WebNotifier` collects instead of sending.** A page is not a chat: the
  answer to a press is the HTTP response. It mints real `(chat_id, message_id)`
  pairs, so a question the control plane asks — a clearance reason, a post URL
  — is routed back exactly as a phone's reply is, which is why the board needs
  no separate flow for "the two decisions a button cannot carry" above.
- **A clip card uploads bytes on Telegram and links a file here.** Telegram's
  servers fetch a URL; on a deployment whose object store listens on loopback
  that fetch resolves for nobody. A browser on this machine can reach the
  bucket, so it is handed the presigned link instead. Declared on the
  `NotificationProvider` port as `fetches_media_urls` rather than sniffed per
  transport — a caller asking "is this the Telegram one" is wrong the moment
  there is a third.
- **An anti-CSRF header stands in for a login.** Loopback stops a stranger; it
  does not stop another tab on this machine aiming a script at this port, and
  the page changes state. Every mutating route wants `X-CROS-Board`, minted
  per process and served with the page, which no cross-origin script can read.

Who the board acts as is `CROS_CONTROL_OPERATOR_IDS`' lowest id. It is not a
password — the fence is the bind address — it is a name, so that "who approved
this" always has an answer. Empty authorises nobody and every mutating route
refuses, which is the same fail-closed rule it has always had.

**Telegram is gone, deleted on 2026-09-29.** The adapter, the `control`
service, the bot CLI and the three push channels that lived inside it — the
nudge digest, the announcer and the per-campaign alert — were removed, not
disabled. What made that a small change rather than a rewrite is the rule the
architecture test enforces: a transport decides nothing, so every gate, token,
audit row and refusal is the code the phone ran, unchanged, and none of it was
ever the phone's.

**What went with it: push.** The board is pull. Nothing in CROS now tells the
operator that something is waiting; `/board` and `/dashboard` answer on demand
and answer completely, and until somebody opens them nobody is told. The logic
for "what is true now and who needs to know" survives in `cros.core.attention`,
which is what the dashboard already reads — so a notification the operator does
not have to ask for is a feature to build on the board, and it is the one thing
the removal actually cost.

### What M3 added

A second pipeline, over content instead of campaigns:

```
REGISTERED → DOWNLOADING → STORED → TRANSCRIBED → INDEXED
```

The same walk drives it (`pipeline.advance_asset`), and the same rules apply:
each step commits on its own, no network call happens inside a transaction, and
a step that refuses stops the walk where it stands.

```bash
python -m cros.cli.assets --file talk.mp4 --campaign <uuid>   # ingest a local file
python -m cros.cli.assets --url https://example.com/talk.mp4  # ingest a link
python -m cros.cli.assets --show <asset-id>                   # the asset and its moments
python -m cros.cli.assets --preview <asset-id>                # re-detect, write nothing
```

**A moment's score is a ranking key, not a prediction.** It orders the candidate
spans of one asset against each other so the best few can be cut first. It does
not say a clip will be watched, accepted or paid for — the same rule that makes
the economic engine publish break-even instead of a views forecast, applied to a
different question. Six signals, all derivable from the transcript and the brief
in front of them, all checkable by hand afterwards:

| Signal | What it measures |
|---|---|
| `duration_fit` | how close the span is to the target clip length |
| `boundary_cleanliness` | does it start and end at a pause or a full stop |
| `sentence_completeness` | do the words themselves begin and end whole |
| `speech_density` | words per second, against a band rather than a maximum |
| `asr_confidence` | the transcriber's own mean, weighted by segment duration |
| `keyword_coverage` | how much of what the brief requires is actually said |

There is deliberately no signal for excitement, emotion or virality: none can be
computed from a transcript without inventing it, and an invented signal with a
plausible name is the most expensive kind of fabricated number, because it looks
like evidence.

**An absent signal is absent, not zero.** The last two are unavailable often —
a transcriber that reports no per-segment confidence, a brief that names no
required words — so the divisor is the weights of the signals actually present.
A provider is not penalised for a field it never claimed to fill. Availability
is fixed for a whole run, which is what keeps the scores inside one comparable.

The weights live in `src/cros/core/policies/content_policy.yaml` beside the other
two policies and under the same rules. Every moment records the
`detector_version` it was found under; moments are never updated or deleted,
because a published clip names one. Re-detecting means bumping that version, and
`--preview` runs the detector against a real asset without writing anything —
the detector is pure, so it is a genuine preview rather than an approximation.

**Ingestion is the one place CROS acts as an HTTP client on semi-trusted input**,
so `infrastructure/media/http_fetcher.py` closes the gap the SSRF guard
documents and leaves to its caller: the name is resolved once, the socket goes
to the address that was validated, and the `Host` header and TLS SNI still carry
the hostname so the certificate is verified against what the operator asked for.
DNS rebinding has nothing left to rebind. Redirects are not delegated to the HTTP
client — each hop is revalidated here, because an HTTP client that follows
redirects on its own has quietly undone every check its caller made.

**Finding nothing is an answer.** An asset whose speech never fills the clip
window reaches `INDEXED` with an empty index and the factors that say why.
Sending it to `FAILED` would claim the media is broken when what happened is that
the detector looked and found nothing.

---

## Quick start

### Requirements

- Docker + Docker Compose v2
- 8 GB RAM free (host runs Postgres, Redis, MinIO, API, worker, beat)
- Python 3.11+ *(only for running tests outside Docker)*

### 1. Configure

```bash
cp .env.example .env
```

Then edit `.env`. Two values must be changed before anything starts:

```bash
POSTGRES_PASSWORD=<choose one>
MINIO_ROOT_PASSWORD=<choose one>
```

Compose refuses to start without them rather than defaulting to a known
password.

Generate the credential-encryption key:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Put the result in `CROS_CREDENTIAL_ENCRYPTION_KEY`. Nothing uses it yet, but the
value must exist before M6 stores any platform token.

For the control plane, name whoever is allowed to decide things:

```bash
CROS_CONTROL_OPERATOR_IDS=<your numeric id>
```

This is not a password — the fence is the bind address, and the `api` service
listens on loopback. It is the name an audit row is stamped with, so that "who
approved this" always has an answer. Leaving it empty is a valid choice and
means nobody is authorised: the board still shows everything and every route
that changes something refuses.

### 2. Start

```bash
docker compose up -d
```

Services: `postgres`, `redis`, `minio`, `minio-init`, `api`, `worker`, `beat`,
`backup`. That is the whole stack — there is no separate control-plane process
any more. Every decision is taken from `/board` and `/dashboard`, served by
`api` on `127.0.0.1:8000` (see "The board" below).

Migrations run automatically, in the `api` container only — if every role ran
them, several containers would race `alembic upgrade head` on startup.

### 3. Verify

```bash
curl http://127.0.0.1:8000/health    # liveness
curl http://127.0.0.1:8000/ready     # postgres + redis + storage
curl http://127.0.0.1:8000/status    # kill switch, environment
```

Only the API is published, and only on loopback. Postgres, Redis and MinIO stay
on the internal network — an exposed database port on a laptop is an exposed
database port on whatever network that laptop joins next.

Check the control plane's credentials without starting the poll loop:

```bash
python -m cros.cli.control --check    # verifies the token and the allowlist, then exits
```

Then message the bot `/help`.

### 4. Link a publishing channel

A fresh install owns no accounts, and eligibility is checked against the ones on
file — so until at least one is linked, every campaign parks asking for one.

```bash
python -m cros.cli.accounts --add --platform tiktok --handle @yours \
    --niche fitness --country FR --language fr --created 2024-05-01
python -m cros.cli.accounts --health <id> --state HEALTHY --reason "..."
python -m cros.cli.accounts --check <id>    # what a brief could test, and what it finds
```

`--add` deliberately leaves health at `UNKNOWN`, and `UNKNOWN` blocks
allocation: an account CROS cannot establish the state of is not a healthy
account. Asserting otherwise is a human act with consequences, so it is its own
command with its own required reason. `--add` prints the exact line to run next
rather than leaving you to discover it after a campaign parks a second time.

An unknown metric is not a zero — a brief that tests it rejects the account
rather than assuming a number — which is what `--check` is for.

### 5. Score what is waiting

```bash
python -m cros.cli.score --all --dry-run     # price the backlog, write nothing
python -m cros.cli.score --all               # score and move every campaign
python -m cros.cli.score --campaign <uuid>   # just this one
```

The dry run is a genuine preview: the engine is pure, so the same inputs produce
the same score the real run would write. Use it to sanity-check the price table
against real campaigns before letting anything transition.

### 6. Index some media

```bash
python -m cros.cli.assets --file talk.mp4 --campaign <uuid>   # store and register it
python -m cros.cli.assets --advance <asset-id>                # transcribe, then index
python -m cros.cli.assets --show <asset-id>                   # the ranked moments
```

Transcription runs locally, on faster-whisper, and is an optional install:

```bash
pip install 'cros[transcription]'      # faster-whisper + CTranslate2
```

Without it, `--advance` still walks an asset to `STORED` and stops there naming
what to install — and the asset is *not* failed. A missing model says nothing
about the media, so it stays re-drivable; only a decoder that choked on *this
file* fails the asset. There is still no default transcriber inside the
pipeline: one that produced an empty transcript would produce an asset with no
moments and no reason why.

An asset that *did* fail stops there for the pipeline and not for you. Where the
bytes are still in the bucket — a transcription that choked, a step run before
its dependency was installed — `--retry` puts it back to `STORED` and walks it
again, on the media already downloaded:

```bash
python -m cros.cli.assets --retry <asset-id>
python -m cros.cli.assets --discard <asset-id> --reason "the source folder is empty"
```

`--discard` is for the other case: a row whose media is gone and is not coming
back. It moves the asset to `PURGED`, which is what that state has always meant,
and the failure leaves the *Broken* card without leaving the audit log. It is not
a "mark as seen" button — there is deliberately no such thing — and it insists on
a reason, because a closed fault with no account of why is indistinguishable a
month later from one swept under the carpet.

Nothing automatic takes either step. The walk has no step keyed on `FAILED`, so
an asset only ever leaves it because somebody typed its id.

**An empty index says which kind of empty it is.** `--advance` prints what the
detector concluded, not just the arrows it walked — six real assets went
`STORED -> TRANSCRIBED -> INDEXED` and indexed nothing, and the command that did
the work never said so. Two empties, told apart: "no span cleared the floor" is
a judgement about footage the detector could read, and "nothing was said" means
it could not read the footage at all. Only the second has an answer, and both
`--advance` and `--show` name it — `python -m cros.cli.clips --edit`, which
reads the footage rather than the words. Game capture and b-roll go that way;
footage with people talking in it goes through `--from-moment`.

**A video with no audio track is refused in those words**, and that took a real
file to find. faster-whisper hands the path to PyAV, which asks for stream
`audio=0` and raises `IndexError: tuple index out of range` when there is not
one — so an ordinary silent video was terminally `FAILED` carrying an internal
decoder fault as its reason. The adapter now asks PyAV the same question first,
with the same library, so the two cannot disagree. A container PyAV cannot open
at all is deliberately *not* answered as "no audio": unknown is not silent, and
letting the decoder raise its own error keeps the check to the one question it
can answer honestly.

Which model runs is `CROS_WHISPER_MODEL` (default `medium`), with
`CROS_WHISPER_DEVICE` (`auto`) and `CROS_WHISPER_COMPUTE_TYPE` (`int8`). The
model and the compute type together are the transcript's cache key — changing
either re-transcribes, deliberately, because different weights and a different
quantisation produce different numbers. The device is not part of it: it changes
the speed, not the output.

**Pin `CROS_WHISPER_LANGUAGE` wherever the language is known.** Auto-detect is a
guess, and on the first real run through this adapter whisper labelled a minute
of English narration `fr` at 0.61 confidence — the words came out right and the
label did not. Pinned, the transcript reports *no* detection confidence rather
than the `1.0` the library returns: nothing was detected, it was told, and a
confidence that is an echo of the caller's own input is the kind of number that
later gets averaged into something.

### 7. Cut a clip

```bash
python -m cros.cli.clips --add-template vertical --spec vertical.json  # what to make
python -m cros.cli.clips --from-moment <moment-id> --template vertical # cut it
python -m cros.cli.clips --plan <clip-id>                              # plan only
python -m cros.cli.clips --show <clip-id>                              # plan + QC
python -m cros.cli.clips --approve <clip-id>                           # you watched it
python -m cros.cli.clips --reject <clip-id> --reason "..."             # terminal
```

The pipeline stops at `VIDEO_REVIEW_REQUIRED` and a machine never leaves it: QC
checked the *file against its plan*, not whether the clip is any good. `--approve`
and `--reject` are the two ways out.

`--reject` requires a reason because `HUMAN_REJECTED` has no outgoing
transitions — no retry, replay or race can revive that clip, so the reason is
the only surviving record of what was wrong with it. Trying again means cutting
a new clip with `--parent <rejected-id>`, which makes a variant rather than a
duplicate. `--approve` takes an optional reason, since approval is the outcome a
button would express with no free text at all.

The kill switch blocks `--approve` and not `--reject`: the switch stops
advancement, not withdrawal, and the person who has just halted everything is
the one who should still be able to clear the review queue.

**Approving does not publish.** The clip stops at `HUMAN_APPROVED` and nothing
picks it up, because publishing has to be told *which channel to post as* — a
decision, not a step. Step 8 makes it.

Rendering needs FFmpeg. It is not a Python dependency and not optional at this
step: `CROS_FFMPEG_PATH` and `CROS_FFPROBE_PATH` default to bare names looked up
on `PATH`. Without it the step refuses and names what to install, exactly as
transcription does — a missing renderer is not a broken clip.

`--plan` is a genuine preview for the same reason `assets --preview` is: the
planner is pure, so what it prints is what a render would execute. It costs one
probe where a render costs minutes.

The walk stops at `VIDEO_REVIEW_REQUIRED`, and that is the design rather than a
gap. **QC answers "is this the file we planned", never "is this a good clip".**
It checks duration, frame, size, audio track and codec — all facts about a
container. Whether the clip is worth posting needs a viewer, and a number
attached to that question would be the most expensive kind of fabrication: one
that looks like it replaces the human review it cannot.

M5 added `workers/pipeline.py`, which walks one campaign as far as it can go
and, since M3 and M4, one asset and one clip as well. It runs because a human
asked it to, from a Telegram button or the CLI — and, since 2026-08-25, on a
timer if you turn one on. That is off by default and stays a deliberate choice:
see "Nothing moves unless somebody asks — unless you turn the sweeper on".

### 8. Publish it — CROS prepares, you post

```bash
python -m cros.cli.publish --prepare <clip-id> --account <account-id>  # the package
python -m cros.cli.publish --pending                                   # what is waiting
python -m cros.cli.publish --package <post-id>                         # a fresh link
python -m cros.cli.publish --confirm <post-id> --url https://...       # it is up
python -m cros.cli.publish --failed <post-id> --reason "..."           # it is not
```

or, from the phone, `/publish` — a card per approved clip with one button per
channel it could go out as, then the package and a card offering `[✓ It is up -
I have the link]`. The link is a reply, not a button; see "the two decisions a
button cannot carry" above.

`--prepare` produces a short-lived download link, the caption exactly as it
should be pasted — with the disclosure and the hashtags the brief obliges
already in it — and numbered steps ending in how to tell CROS it is done. That
is the whole of **assisted mode**, and the port calls it a first-class success
case rather than a degraded one: it needs no API, no token and no audit, because
the final action is a person on their own phone.

**Nothing in this step claims anything was published.** `--prepare` records a
post in `PENDING` and moves the clip to `PUBLISH_PENDING`. Only `--confirm`,
with a URL a human pasted, reaches `PUBLISHED` — and the URL is mandatory,
because it is the only handle CROS has on a post it did not make: M7 measures
from it, a dispute is argued from it, and a takedown is checked against it.

`--package` exists because **the link inside a package expires** (SPEC 39). An
operator who prepared a post yesterday and is only now at their phone has a dead
link, and until this the only way to a live one was `--prepare` again — which
reads like a second attempt even though it is idempotent, and asking somebody to
re-run the command that *creates* things in order to read something is how they
eventually run it with the wrong account.

Preparation is idempotent on (clip, account, platform). Preparing twice returns
the first attempt rather than making a second post — once real adapters exist
that is the difference between one upload and two, and idempotency that starts
being true only then is idempotency nobody has tested.

Only a channel declared fit to publish may be posted as (`HEALTHY` or `WATCH`).
A new channel starts at `UNKNOWN` and is refused here, naming the command that
changes it — see step 4.

**And only a channel the brief accepts.** A post from a channel outside the
advertiser's stated audience is unpayable, and the campaign refusing to credit
it is the only thing that would ever have said so — after the work was done.
CROS knew at the eligibility gate and used to throw the answer away into an
audit payload; `--prepare` now asks it again and refuses. `/publish` asks the
same question and only renders buttons for the channels that pass, naming the
others with the reason rather than dropping them.

Two details that took the care:

- **It is recomputed, never read back.** The gate ran against the inventory on
  the day the campaign was scored. What matters at publication is whether *this*
  channel meets the brief *now*, and both the account row and the parsed spec
  can have moved since. A stored verdict would be a fact about a Tuesday.
- **Health is not part of the question.** Allocation wants `HEALTHY` alone;
  publication accepts `WATCH` too. Asking the whole eligibility gate here would
  have withdrawn every `WATCH` channel from service as a side effect, so the
  brief half is asked on its own — which is the M2 rule one gate further on: a
  policy number can be moved, **a brief cannot**.

An unknown metric is refused, not assumed. A channel whose niche nobody typed in
fails a brief that requires one, exactly as a wrong niche does — the message says
which, so the operator knows whether to fix a figure or pick another channel.

**Nothing chooses the channel.** That is still the operator's, and deliberately:
a clip that fits three channels is a scheduling question, and nothing tracks
posts-per-day usage to answer it with.

The kill switch stops `--prepare` and not `--confirm`. The asymmetry is the same
one the clip decisions carry: preparing is work the system does and is halted,
but a clip a human already posted is *already public*, and refusing to write
that down would leave CROS's picture of the world wrong in the one direction
that matters.

**Automatic publication is live on YouTube**, behind the same `Publisher` port
these commands already call — `--publish <post-id>` uploads, and the commands
did not change. TikTok and Instagram have no developer access and stay
assisted, which is a legitimate permanent answer.

**What the platform did with the upload is read back from its own answer, never
assumed from the config.** `CROS_YOUTUBE_PRIVACY_STATUS` is a request, and an
unaudited API client's uploads are locked to private whatever it says —
YouTube's unappealably. So the response's `status.privacyStatus` becomes the
post's first observation, at publication, before a single view exists:

```
  PRIVATE - what the platform did with it, not what was asked
  for. It earns nothing until you change it there, and it stays out of the
  view history until a reading says otherwise.
```

That reading goes in through `record_observation`, the same door every other
one uses, so it is checked the same way and it fires the same
`POST_NOT_REACHABLE` event. **An audience on its own counts as an
observation** — the rule that an empty one is refused is about a person who
opened the app and typed nothing, and "the platform says this is private" is a
fact read off the platform. A platform whose answer says nothing about the
audience records nothing, because that is not a reading either.

This exists because the first post CROS ever published went up private under
the old default and spent three days `LIVE` in the database at five views while
nothing said so. The answer was in the upload response the whole time.

### 9. Measure what it did — and get paid

```bash
python -m cros.cli.measure --live                                  # what to measure
python -m cros.cli.measure --observe <post-id> --views 12000 --credited 9000
python -m cros.cli.measure --submit <post-id> --claim 12000        # claim it
python -m cros.cli.measure --accepted <submission-id> --reason "..."
python -m cros.cli.measure --paid <payout-id> --amount 20.00
python -m cros.cli.measure --reconcile <campaign-id>               # owed vs received
```

or, from the phone, `/posts` — live posts with the ones nobody has measured
sorted first, each with a `[Record views]` button that asks for the number and
takes it as a reply. It records `HUMAN_ENTRY`, exactly as the terminal does, and
it refuses `12.3K`.

Every number here **can** be typed in by a person, and on every platform but
YouTube it has to be — that is not a workaround: an operator who can paste a
post URL can read the view count beside it, and a number a human read off a
dashboard is a better fact than a number nobody has. YouTube is read
automatically on a schedule, because the grant that uploads also reads.
`evidence_source` is recorded on every observation and every payment, because a
figure typed off a dashboard and a figure pulled from an API are different
claims and a dispute has to say which.

**Observed views and credited views are never the same field.** What a post
shows publicly is evidence; what the campaign's own dashboard credits is what
the money is priced from, and it is usually smaller. A payout expectation is
computed from the credited number only — never from the observed one, and never
from a rate CROS guessed at.

`--reconcile` compares what the brief owes against what arrived and prints
where they disagree: short payments, accepted-and-never-paid, posts that went
live and were never claimed, and posts nobody can price. It changes nothing —
opening a dispute is a separate verb, because accusing a counterparty is a
decision a person makes.

**Nothing here estimates.** A post nobody measured stays unmeasured; a
submission with no answer is not a rejection; a missing payment is not a
payment of zero. That is also why `--observe` refuses an empty observation: a
person who opened the app and typed nothing has not measured a quiet post.

`--removed` records a takedown, and it is the one place the system decides
something on its own: the account is quarantined immediately, because a takedown
*is* the platform acting on that channel. Only a human can release it again.

**A post the platform will show nobody is not a post that did badly.** Every
reading records who could watch it, and CROS's own first publication spent three
days `LIVE` in the database while YouTube had it `private` — five views, all of
them the owner's, on their way into the median that prices the next campaign.
So a post whose latest reading says `private` is **excluded from the view
history**, named on `--live` and on `/posts`, and refused by `--submit`, because
a claim on a link the reviewer cannot open is a claim they will reject. The
count itself is still printed: hiding it would leave nobody able to tell a post
that went private yesterday from one nobody ever saw.

`unlisted` is deliberately **not** the same answer. An unlisted video is
watchable by anyone holding the link, which is exactly how a campaign's reviewer
opens one — it earns less because nothing distributes it, not nothing. And an
audience nobody has *reported* is not an accusation either: every observation
taken before this was recorded carries none, and reading that as "private"
would refuse the entire back catalogue. The remedy is a measurement, not a
command — change it on the platform, and the next reading puts the post back in
the history by itself.

A post that is live and has never been observed shows **"never measured"**, not
zero views, and sorts to the top of `/posts`. Those are different facts: a post
nobody has opened has not done badly, and a row saying otherwise would drag down
the median every later forecast is computed from.

**This is what makes expected value computable.** The engine has carried an EV
path since M2 that refused to run without observations. It now reads the median
views of comparable posts — same platform, published at least
`observation_maturity_days` ago, one number per post — and reports the sample
size beside every score so weak evidence reads as weak.

---

## Architecture

```
cros/
├── core/                    ← pure domain. No I/O, no SQLAlchemy, no vendors.
│   ├── domain/              ← states, transitions, events, RulesSpec
│   ├── economics/           ← cost, break-even, saturation, capacity, ranking,
│   │                          and what a brief owes for a published post
│   ├── content/             ← moment detection: which span is worth cutting
│   ├── measurement/         ← view history and reconciliation, both pure
│   ├── render/              ← what a clip will be, and whether the file matches
│   ├── control/             ← what a human may do, declared as data
│   ├── policies/            ← ethical, economic and content policy YAML + loaders
│   ├── ports/               ← the interfaces to the outside world
│   ├── services/            ← idempotency, kill-switch contract
│   ├── config.py            ← environment-only configuration
│   ├── redaction.py         ← secret scrubbing
│   └── logging.py           ← structured logs + correlation ids
│
├── control/                 ← what happens when an action is taken: the
│                              transaction, the queue, the rendering. Transport-free.
├── campaign/discovery/      ← ManualIngestSource (the default path)
├── infrastructure/
│   ├── postgres/            ← models, migrations glue, audit, transitions,
│   │                          kill switch, idempotency store, action tokens,
│   │                          assets, transcripts, moments
│   ├── media/               ← HTTPS fetcher, pinned to the validated address
│   ├── providers/           ← real AI adapters: faster-whisper transcription,
│   │                          the ollama client, and `wiring.py` — the one
│   │                          place that attaches every machine to a process
│   ├── publishing/          ← assisted publication: CROS prepares, a human posts
│   ├── measurement/         ← manual metric and payout collectors
│   ├── video/               ← the FFmpeg renderer: plan in, measured file out
│   ├── storage/             ← S3/MinIO adapter
│   ├── security/            ← SSRF guard, credential encryption
│   ├── workers/             ← Celery app, execution guards, campaign tasks,
│   │                          asset, clip, publish and measurement tasks,
│   │                          and the walk
│   └── fakes/               ← in-memory implementation of every port
├── cli/                     ← `python -m cros.cli.control`, `.score`, `.assets`,
│                              `.clips`, `.inbox`, `.drive`, `.accounts`,
│                              `.publish`, `.measure`
└── api/                     ← health, status, and the dashboard pages:
                               board, montage, clips, earnings, accounts
```

The control plane is three layers on purpose. `core/control` holds what an
action *means*; `control/` holds what happens when one is taken; and
`api/board.py` is the transport in front of that, and `infrastructure/telegram`
was another until 2026-09-29. Neither the CLI nor a transport decides anything —
a transport that could decide would be a second
place where the rules live.

**The dependency arrow points inward only.** `cros.core` must never import
`sqlalchemy`, `celery`, `boto3`, `fastapi`, `telegram`, `openai` or any other
implementation. That is not a convention — `tests/architecture/` parses the AST
of every domain module and fails the build on violation.

---

## Design decisions worth knowing

### Discovery is manual by default

The specification asks for automatic discovery adapters *and* forbids scraping,
anti-bot circumvention and unauthorised private APIs. Campaign-reward platforms
do not appear to publish a listing API, so an automatic adapter would have to
break one of those rules.

Resolved in the open rather than silently: `ManualIngestSource` is the nominal
path — you forward a link or brief, and CROS does everything from there.
Deduplication, parsing, all four gates, scoring and ranking are unchanged. An
automatic source is added per platform the moment a documented, sanctioned API
key exists, and `supports_polling()` is how a source declares which kind it is.

### Two ingresses, two different ways of knowing who sent a brief

Two sources poll, and both poll something the operator owns rather than a
platform that never agreed to be read: a **mailbox** (`cros.cli.inbox`) and a
**Drive folder** (`cros.cli.drive`). That is what makes `supports_polling()`
true for them and false for everything else — the operator's own storage, the
operator's own credentials, the vendor's own documented API.

They share one vocabulary, in `campaign/discovery/trust.py`: a brief is either
`verified` or `quarantined`, a quarantined brief is *ingested and visible*
rather than dropped, and the reason travels with the verdict. They do not share
how the verdict is reached, because the two ingresses know who sent something in
genuinely different ways:

| | Mailbox | Drive folder |
|---|---|---|
| Who claims to have sent it | a `From` header the sender wrote | Google's record of the file's owner |
| So the check is | the allowlist **and** the host's DKIM/SPF stamp, because a header alone is forgeable | the allowlist against that record, and nothing else — there is no signature to verify and none is invented |
| What it cannot see | — | a **shared drive** records no owner at all, and a collaborator can rewrite a file somebody else created |
| Marking it done | `\Seen`, after it becomes a campaign | **nothing** — the grant is read-only |

The last row is the design decision with the widest consequences. There is no
read flag on a Drive file, so "already ingested" could only be recorded by
moving, renaming or stamping the file — all of which need write scope over the
operator's Drive. Instead the folder is re-read, `since` narrows it, a size cap
is applied to *metadata* before any bytes are fetched, and the duplicate is
caught downstream on the content hash. CROS can read that folder and cannot
change it.

Two consequences worth knowing:

- **An edited brief becomes a second campaign, not a silent no-op.** A file is
  mutable and a message is not. Keying on the file id would make an edit collide
  with the version already scored and be ignored — an operator fixing a brief and
  being told nothing. Two visible campaigns is the better failure, and the file
  id travels on both so they can be related.
- **An unowned file is quarantined, not trusted for being in the folder.** Being
  somewhere the operator controls is not provenance: anyone the folder is shared
  with can drop a file in it. And a file whose *last modifier* is not on the
  allowlist is quarantined even when its owner is, because the text that becomes
  the prompt was written by whoever changed it last.

### The risk gate is asked about *this* campaign

`RiskContext` carries execution facts a brief cannot supply. One of them —
which publishing adapters are wired — genuinely belongs to the process and is
declared once at start-up. The other two do not: which platforms a campaign
would be posted on, and how many channels there are quarantined. Those are read
from the accounts table per campaign.

They were defaults for every campaign until this, which made two real factors
unraisable. Neither can talk a risk level *down* — both only add factors — so
what was wrong was silence rather than a wrong verdict, and the fix is written
to keep it that way: the targets are the permitted channels where any exist, so
owning a YouTube channel does not raise "outside the brief" against a TikTok-only
brief that will be posted to TikTok. Only when *nothing* linked is permitted does
the factor fire, which is the case worth hearing about — a campaign that cannot
be served at all, said before a render is spent on it.

### Nothing moves unless somebody asks — unless you turn the sweeper on

For most of this project's life that was a property rather than an accident:
`advance` walked one campaign because a human pressed something, and no timer
called anything. It is still the default. `CROS_SWEEPER_ENABLED=false` ships in
`.env.example`, and turning it on reopens the property deliberately.

What the sweeper may touch is not a list it owns. An entity is sweepable exactly
when its state is a key of the pipeline's own `STEPS` table — the same table the
manual walk reads — so `RECOMMENDED`, `REVIEW_REQUIRED`, `MANUAL_JOIN_REQUIRED`,
`VIDEO_REVIEW_REQUIRED`, `QC_PENDING`, `DOWNLOADING` and every terminal state are
outside it by construction. A second list here would be a second opinion, and the
two would drift.

Three restraints beyond that:

* **stillness** — an entity is only picked up once it has held its state longer
  than the grace period, so the sweeper cannot race the worker it exists to
  rescue;
* **a budget** — a gate that fails on a provider error leaves the state
  unchanged, so without one the same entity would be retried, and the same call
  paid for, every tick for ever. Attempts are counted in the append-only audit
  log and run out;
* **the kill switch**, inherited rather than re-implemented: every step in those
  tables is already a guarded task;
* **a free model**, added 2026-09-25. The campaign walker goes through the
  parser and the ethical gate and both call a model; the asset and clip walkers
  are local compute on hardware already paid for. That difference used to live
  in `CROS_SWEEPER_KINDS`, whose default left `campaign` out — a memory, which
  held right up until somebody pointed `CROS_LLM_PROVIDER` at a hosted API and
  changed what every tick costs without touching the list. Now the provider
  decides: `sweep_tasks.kinds_from` drops campaigns whenever the configured
  model bills, whatever the setting says. So a deployment running a local model
  carries a brief from discovery to a score without being asked, and pointing
  it back at a hosted API stops that by itself.

The consequence on this machine is worth stating plainly, because it is the
opposite of how the section above opens: **with `ollama` wired and the sweeper
on, CROS discovers, parses, reviews and scores campaigns entirely by itself.**
What it still cannot do is decide. Every automatic path ends at a state the
`STEPS` table does not contain, which is where a person is owed an answer.

And one choice, added 2026-08-27: **what a tick spends its batch on is the
best-ranked work available, not the oldest.** Every tick chooses — the batch size
is a cap, and under any backlog at all picking one clip is picking against
another. It orders by `cros.core.economics.ranking`, the same key the
recommendation list sorts by, reading each candidate's campaign score from
`campaign_scores`; a sweeper with its own notion of "best" would be a second
opinion about the only thing CROS is for. A campaign nobody has priced yet ranks
with `UNSCOREABLE` — above what is known not to be worth doing, below what is —
because being priced is what the sweep is about to do to it, and ranking the
unscored last would mean a campaign is never advanced far enough to find out it
was the best one available. The sort is stable, so age still decides between two
entities of the same campaign.

And one record, added the same day: **a sweep that moves nothing writes down what
stopped it.** `SWEEP_ATTEMPTED` says the machine picked something up;
`SWEEP_STALLED` says what happened next, and the refusal on the following tick
repeats it — *"already swept 3 times without moving — last time: stayed in
STORED, then stopped: No transcription client is configured"*. The count alone is
the question; this is the answer. It is not counted against the budget:
`SWEEP_ATTEMPTED` is the budget, and counting the outcome as a second attempt
would silently halve it.

`python -m cros.cli.sweep --dry-run` prints exactly what the next tick would pick
up, **in the order it would pick it up**, with the verdict it ordered by beside
each line and — for anything over budget — what stopped it last time. It works
whether or not the sweeper is on, which is the right way to decide whether to
turn it on.

`--report` is the other direction, and it is what makes the ordering falsifiable:
what every tick *already did*, per campaign, in that same ranking.

```
In 3 day(s) the sweeper made 53 attempt(s) across 8 campaign(s): 53 moved something, 0 stalled.

  AiXFunded  RULES                              VIABLE            not measured
      27 attempt(s) over 12 entities: 27 moved, 0 stalled
  SEGA - Crazy Taxi: World Tour - Multiplayer   never scored      not measured
      18 attempt(s) over 6 entities: 18 moved, 0 stalled
```

A campaign near the top of that list with many attempts and no movement is the
one sentence the whole feature exists to produce. Two things it will not do: it
reports **`not measured`** rather than `$0.00` for a campaign no payout has been
recorded against — nobody has looked, which is not the same as nothing came back
— and it computes no rate of return, because with no matured observations that
would be an invented number.

### An adapter nobody wired is an adapter that does not exist

`infrastructure/providers/wiring.py` is the single place that attaches machines
to a running process, and it is there because this project has now been caught
by the same defect four times:

* nine of twenty Celery tasks were never registered — every Telegram button that
  re-entered the pipeline enqueued a task the worker threw away;
* the campaign source registry was populated only by two CLIs, so the scheduled
  poll would have fired into "No campaign source is configured" every ten
  minutes;
* `cli.sweep --once` walked the pipeline in its own process and had no brief
  parser, spending a campaign's sweep budget on a step that could never run;
* and — found in production on 2026-08-27 — **the worker had no storage, no
  fetcher, no transcriber and no renderer**, because `configure_content` was
  called by `cli.assets` and by nothing else. Seven real assets sat at `STORED`
  with twenty-one spent sweep attempts between them. Three whole machines, dead
  in the worker since M3.

Every one was an adapter that existed, was correct, was unit-tested, and was
never handed to the process that needed it. A green suite says nothing about
whether the system runs.

The guard is a test that discovers rather than lists: it walks
`cros.infrastructure.workers`, finds every `configure_*` entry point there is,
and fails if the production wiring never mentions one. A machine added tomorrow
and forgotten tomorrow breaks that test, which is the only kind of guard that
survives the commit that would have introduced the fifth occurrence.

### The audit log cannot be edited

`events` is append-only, enforced by a PostgreSQL trigger — not by application
convention. `UPDATE`, `DELETE` and `TRUNCATE` are all refused by the database:

```
ERROR:  events is append-only; UPDATE is not permitted
```

An audit log that can be edited is not evidence, and the dispute files planned
for M7 are only worth anything if this holds.

### A brief's platform name is not a platform

A brief is prose. It says "YouTube Shorts", "IG Reels", "Shorts"; CROS's own
vocabulary is the value in `accounts.platform`. Comparing the two with `in` gave
two wrong answers on the first real brief that reached either gate — the risk
gate raised `platform_not_permitted` HIGH against the only channel the operator
owns, and the eligibility gate ruled that channel ineligible, which is terminal.

`core/domain/platforms.py` maps surface forms onto the vocabulary and **refuses
to guess**: an unrecognised name is tidied for case and spacing and otherwise
left alone, so a brief naming "Snapchat Spotlight" still compares unequal to
every channel that exists, still raises the factor, and still says the right
thing. Never a similarity score — a platform that is *nearly* the right one is
the wrong one, and the cost of guessing is posting where the brief does not pay.

### Rejection is terminal, structurally

`HUMAN_REJECTED` and `QC_FAILED` have **no outgoing transitions**. No retry,
replay, race or future code path can walk a rejected clip into `PUBLISHED`.
"Regenerate variant" creates a *new* clip with a `parent_clip_id`; it never
revives the old one.

### The model may harden a verdict, never soften one

The EthicalGate has two layers. The deterministic denylist runs first; a
`REJECT` there returns immediately, with **no model call at all**. Otherwise the
model runs and the two verdicts are combined with a maximum over severity
(`APPROVE < REVIEW_REQUIRED < REJECT`).

There is therefore no code path in which a model makes an outcome more
permissive. That is checked exhaustively over all nine verdict combinations, not
by example.

Any failure of the model layer — timeout, refusal, truncation, unparseable JSON,
a verdict string the schema does not know — yields `REVIEW_REQUIRED`. A broken
provider must never be able to produce an approval.

### A human may release a finding, in writing

`REVIEW_REQUIRED` means *a human decides*, and until 2026-08-25 there was no way
for a human to decide **yes**. The first real brief driven the whole way parked
three times and each park was the same shape: a pattern matched a word the brief
was *forbidding*, then the model deferred because the brief does not describe its
own source material, then the risk gate raised HIGH on eight clauses the operator
had just finished reading. Every exit led back into the same wall.

A clearance closes it, and its shape is the safety argument:

* it names the **finding**, not the campaign — `crypto_assets`, or
  `model_judgement`, or `risk:unparsed_clauses`;
* it is scoped to the **brief's hash** and the **policy version**, so editing the
  brief or tightening the policy revokes it with nobody having to remember;
* the **reason is mandatory** everywhere it can be granted, because six months
  later that sentence is the whole of why;
* and it moves the campaign **back to the first gate, not past the gates**. All
  of them run again; anything else wrong parks it a second time.

Three things can never be released. A `REJECT`, because what CROS will not
promote at all is written in `ethical_policy.yaml` and a per-campaign exception
would make that file advisory — change it by editing the YAML and bumping its
version, which is a decision with a diff. A verdict the model never gave, because
a timeout is not a judgement and overriding one would approve a brief nothing
assessed. And a risk factor that is not about *reading*: `unparsed_clauses` is
acceptable because its whole content is "nobody has looked at this", while
`platform_not_permitted` is a fact about which channels exist and no sentence
changes that.

`python -m cros.cli.review --show <id>` says what is releasable, and `--clear`
releases it. Both are also on Telegram, where the reason is asked as a question
because a button carries no free text.

### The clauses the parser could not map are shown, not counted

A release is a claim to have read something. Until 2026-08-27 there was nothing
to read: a parked campaign said *"the parsed spec is incomplete: 16 clause(s)
could not be parsed"* and stopped there, on the card and at the terminal alike.
The clauses themselves had been on file since the parse — `unparsed_clauses` is
a column of the stored spec, verbatim, because the prompt asks for them
verbatim — and no surface ever printed one.

What they turned out to contain is the argument for the change. On the first
real brief they were: a link that MUST be in the channel bio, an overlay text
the video MUST carry, a minimum length of 20 seconds, and a pinned comment
carrying a referral code that is **required for payout** above 100K views.
Those are not parser debris. They are the conditions the money is paid under,
and CROS enforces none of them — which is exactly why the person deciding has
to see them.

They arrive **above** the card rather than on it. A card is read at the top and
pressed at the bottom; sixteen clauses in between would push every button off
the screen, which is the reason cards clip their reason text in the first
place. So the obligations come first, in their own message, split across
several when a brief is long enough to exceed what Telegram will accept — split
rather than shortened, because half an obligation still reads like a whole one.

`--show` prints them at a terminal too, with the parser's own warnings
underneath: a clause it *did* map but was unsure of is not what parked the
campaign, and is the other half of what somebody releasing it wants to have
seen.

They are shown **again at publication**, and that is not repetition. Several of
them can only be honoured in the minute after a post goes up - a link in the
channel bio, a pinned comment carrying a referral code - and by then the
campaign card that showed them was read days ago on another screen. So the
clauses travel with the publication package: `cli.publish --package` prints all
of them, and the prepared card on Telegram carries as many as fit and names the
terminal for the rest. That card answers a button press with one message and has
nothing to split into, so it is the one surface in CROS that will drop content -
and it says how much, because ending early in silence is the failure this whole
line of work exists to close.

What none of it does is *enforce* anything. A campaign released this way still
produces clips with no overlay text and publishes to a channel whose bio CROS
has never read. Showing the obligations is what makes the decision real;
enforcing them would need the schema to hold a requirement it could not parse.

### Six ways burned text can be in the file and not on the screen

QC answers "is this the file we planned" and has never claimed to answer "is
this any good". Between those two questions sits a class of defect that passes
every check and is obvious in a single frame, and on 2026-08-27 six of them were
found by pulling frames out of real clips and looking at them:

| What was wrong | Why nothing caught it |
|---|---|
| An edit could carry **no captions at all** — refused by the planner | The refusal was correct about the clock and wrong about the conclusion |
| The blurred background was still **legible** | A blur strength checked against a face, never against a page of text |
| Captions sat **under TikTok's own interface** | `drawtext` used the policy's safe bands; libass used a sixteenth of the frame |
| The discount code was **white on white** | A template names its text colour and cannot name the footage's |
| The code was **missing two digits** | `drawtext` draws one unwrapped centred line and clips both ends |
| Containers **refused every render that burns text** | `.env` names a Windows font path; a Linux image has no such file |

The fixes share a shape. An outline colour is *derived* from the text's own
luminance rather than configured, because what it has to contrast with is the
footage. A font size is *reduced to fit* rather than trusted, against a
per-character advance that was **measured** — the real string rendered at five
sizes in the container's own bold face, reaching the frame edges at 56 points,
which is 0.64 of the size and not the textbook 0.5 that let the first attempt
through still clipped. And captions now follow an edit: each piece plays for
exactly as long as its span, so re-timing cues onto the finished clip is
arithmetic, done in `cros.core.render.captions`, with cues clipped at a join
because the audio is too.

### A blurred fill loses nothing and can still waste two thirds of the screen

`BLUR` was added because `CROP` on a 16:9 screen recording discards 68% of the
width and `PAD` leaves the picture a strip in the middle. It fixes the first
complaint and not the second: drawn edge to edge, a 16:9 source is **607 pixels
of a 1920-tall frame**, so two thirds of what a viewer sees is the blurred copy
of the third that matters. QC cannot see it — the frame is exactly the size that
was planned.

`fill_zoom` draws the picture wider than the frame and crops it back, which is
the only operation that makes it bigger: *fitting* can only ever fill the
narrower dimension. The trade is fixed by geometry, and both halves of it are
disclosed on the plan because they move against each other:

| zoom | fills | keeps of the source width |
|---|---|---|
| 1.0 | 32% | 100% |
| 1.35 | 43% | 74% |
| 1.8 | 57% | 56% |

Which one is right depends on the footage and nothing in CROS knows that. Slides
with figures at the edges want a low zoom; a talking head takes 2.0 happily. A
zoom on `CROP` or `PAD` is refused where the template is written rather than
ignored at render time — one mode already fills the frame and the other exists
to lose nothing.

### A line limit is not a limit on what is said

Burned captions dropped every word past the template's line count, and the
docstring defending it argued about the box while the words paid for it. At a
6.2% font the frame allows 16 characters a line, so two lines hold 32; real
transcript segments average 71 and reach 123. Measured over six of them, **35%
of the characters reached the screen**.

A segment too long for one screen now becomes successive screens sharing the
segment's own time window, split by character count rather than evenly — speech
is roughly uniform in characters per second, so a page carrying twice the text
earns twice the time. Nothing is on screen while the next sentence plays, and
nothing is thrown away.

The transcript was never the problem, which is worth stating because it was the
first suspect: 143.8s of audio, 27 segments, 93% covered, no gap over 1.5
seconds. What Whisper gets wrong is accuracy — "Annex generation" for "a next
generation" — and that is a different fix.

### A caption is followed, not read

A short is watched with the sound off, which makes the caption the audio track -
and a screenful of words arriving at once is a paragraph to read rather than a
voice to follow. So the word being spoken is lit, and the caption moves at the
speed of the speech. It is the single most recognisable property of short-form
captioning and it is not a style: it is word timings, which the transcript did
not carry until it was asked for them (`word_timestamps=True`, on every call).

Three things follow from having the real boundaries rather than a guess:

- **Nothing divides a duration by a word count.** A highlight interpolated
  across a sentence is right on the first word and wrong by the fourth, which
  reads as broken rather than as approximate.
- **A page ends exactly where the next page's first word begins.** The still
  caption shares a segment's window between screenfuls by character count,
  because that is the best available guess when nothing knows when anything was
  said. Here something does.
- **A page holds 18 characters over 2 lines**, capped by the render policy. 42
  over 2 is what a *subtitle* should be, and a template saying it is not wrong -
  it is answering the other question - so it is narrowed and the plan discloses
  it rather than being refused.

The emitted form is one ASS `Dialogue` per word, each carrying the identical
page text with a different word wrapped in a colour override. Identical text is
what keeps the line from re-wrapping, re-centring or jumping as the highlight
travels - and it is why the highlight is a colour and not a scale.

A transcript decoded before word timings existed has none, and then the caption
is the still one and `ffmpeg.captions_not_timed_to_words` says how often. The
transcript cache is keyed on the model rather than on the options, so an asset
has to be re-transcribed to gain them.

### The silence between the words is the clip's worst enemy

A cut is chosen by transcript segment, and a segment's boundaries sit in the
pause either side of the speech - the decoder waits to be sure a sentence has
ended before it closes one. Every piece of a montage therefore began with a
fraction of a second of nothing and ended with more of it, and a six-piece
montage carried eleven of them. **None of it was visible anywhere**: the span
was right, the transcript was right, the plan was right, QC passed.

`cros.core.content.pacing` moves the boundaries to the words and only inward,
leaving `lead_in_s: 0.12` in front and `tail_out_s: 0.22` behind. Those pads are
the sound rather than a safety margin: cutting on a word's measured start clips
its attack, and cutting on its measured end truncates the trailing consonant and
the room tone under it, which is why the tail is the larger.

It also takes the pauses out of the *middle* of a cut - anything over
`min_pause_s: 0.60`, leaving `keep_pause_s: 0.18` where each one was, because two
sentences butted directly together sound like one with a word missing.

That last one changes what a piece is. `AssemblyPiece` holds a source and one or
more spans, and the policy's `min_piece_duration_s: 4` is checked against the
*piece*: the floor exists so a cut does not land inside a spoken word, and a
continuation resumed after a removed pause lands in silence by construction.
Cues are re-timed per span, or every caption after a removed pause is late by
the length of it.

The guard worth knowing is `max_trim_s: 2.0`. Above it a boundary is left alone
rather than clamped - a pause that long is not a decoder's boundary, it is a
mistimed word, a span of music, or a silence somebody chose. A test found what
the alternative costs: one word mistimed near the end of a four-second cut asked
for 3.87s off the front, leaving a 0.13s piece that the floor would then refuse.
One bad timing, one lost edit.

Measured rather than argued. A file with 1.02s, 2.00s, 3.00s and 2.99s of real
silence in it came out the far end with **no silent stretch over 0.3s**.

### A clip card said what the file was and not what the edit did

Approving a clip is a claim that a person watched it. The card carried its size,
its shape, its duration and its hook - and nothing that told the person what to
watch *for*. A montage whose silence had been cut out of the middle of a
sentence, whose crop moved, and whose captions followed the voice looked exactly
like one where none of that happened.

All of it was on the row: `clips.render_plan` holds the whole planning result,
factors included, and `clips.assembled_from` holds what each piece cost. It was
simply never read. So the card gains a block, derived from the stored plan
rather than recomputed - a template edited since would make a recomputed answer
a description of a clip nobody rendered:

```
How it was cut:
- Cut from 3 pieces across 2 sources; every join is audible.
- 3.5s of silence removed, 1 of them mid-sentence.
- Captions follow the spoken word.
- The crop is placed where the picture is, and moves once.
```

Followed by the plan's **adjustments and not its disclosures**. A disclosure is
CROS saying what it did; an adjustment is CROS saying the clip is not the one
the template asked for, and only the second names something to fix. A card that
lists both is a log.

It never raises. Every input is JSONB written by a version of this code that no
longer exists, and a card that cannot describe the edit is still a card worth
sending - one that fails while formatting is a decision nobody gets to make.

### The scenarios, and what each one gets

One template, and the footage decides. Nothing below is chosen per clip.

| The source is | It gets | Decided by |
|---|---|---|
| Two people side by side | **Stacked** — each at full width, one above the other | measured, per cut |
| A cut of that clip that is *not* two people | Blurred fill | measured, per cut |
| One camera, a screen share, a full-frame graphic | Blurred fill — nothing is cropped away | measured |
| Already as tall as the output, or taller | **Left alone** — scaled to fit, nothing composed | geometry |
| Square, or anything wider than 9:16 | Blurred fill | geometry |
| Geometry nobody measured | Blurred fill | the safe answer |
| Carrying its own burned-in subtitles | **No captions of ours** | `--subtitled`, by a person |
| A montage mixing subtitled and clean footage | Captions, on the clean pieces only | measured, per piece |

Two of those rows were silently wrong until every scenario was rendered
together. An already-upright source went through the fill, which draws it wider
than the frame and takes the sides off — it came out blown up with the top of a
head missing and nothing in the plan said so. And the caption sat at the bottom
of a stacked frame, which is the lower speaker's face.

`tests/unit/test_scenarios.py` is the table above, checked against the template
in the repository rather than against settings written in the test. A change
that improves one row and breaks another fails it.

**The one row a person still has to answer** is burned-in subtitles. No probe
can see them — they are pixels — so it is recorded once on the asset:

```bash
python -m cros.cli.assets --subtitled <asset-id>
```

### One template, and it is in the repository

`templates/vertical.json` is the standard vertical clip, and until 2026-09-05
there was no such file: every clip was assembled from settings chosen at the
time, which is why two clips could differ for reasons that had nothing to do
with the footage.

```bash
python -m cros.cli.clips --add-template vertical --spec templates/vertical.json
```

**Nothing in it is decided per clip.** Two things depend on the source and both
are measured rather than set — whether a cut is two people side by side, and
where the words fall. Everything else is the same file every time, so two clips
that differ do so because the footage differed.

It covers both kinds of footage on its own, which is why there is one template
and not two: `fit: STACK` stacks the two speakers when a cut is a two-shot, and
falls back to the blurred fill at `fill_zoom` on every cut that is not — per
cut, disclosed, without anybody choosing.

JSON has no comments, and a template is the one file here a person is expected
to read before editing. So **a key starting with `_` is a comment** and is
dropped on the way in. That does not weaken `extra="forbid"`, which is
load-bearing: `_capttions` is a comment, `capttions` is a refusal.

### Cropping is the wrong verb for footage that was already edited

A recording of a video call is not a camera shot. It is a composed frame: a
b-roll strip along the top, two participants side by side in the middle, a
sponsor banner across the bottom. Every mode CROS had answers "which part of
this picture survives", and on that frame every answer is bad — a 9:16 crop
keeps 29% of the width and lands on a pot plant; a blurred fill keeps all of it
and fills a fifth of the screen. Both were rendered on the operator's own
interview and both were rejected, in their words, as "de la merde".

What a human editor does with an interview is not a crop. They **stack the two
speakers** — each at full width, one above the other — and the frame is full of
faces instead of 29% of one. `FitMode.STACK` is that, and on a 1080x1920 output
each half is 1080x960.

**The band and the seam are measured, never configured.** A template stating
them would describe one recording, and the same campaign's next file has the
banner somewhere else. What is measured is *motion*: a video tile moves, and a
banner, a b-roll strip and a screenshotted article do not. Three numbers come
out of it and each rejects a case the others let through — the height of the
moving band, how deep the quiet column at the middle is, and how evenly the
motion falls either side of it. The thresholds in
`cros.core.render.layout` are written beside the measurements that chose them.

**It is detected per cut, and declining is most of the job.** The same recording
cuts to a full-frame article several times a minute, and stacking the halves of
an article gives two unreadable columns — silently, because the clip renders and
QC passes. So each cut carries its own `TileBand`, a cut that is not a two-shot
falls back to the fill, and a template that never finds one says
`no_two_shot_to_stack` and behaves exactly as it did before stacking existed.

### A crop was always in the middle, whatever was in the shot

16:9 into 9:16 keeps the middle 32% of the width. A blurred fill at `fill_zoom`
1.8 keeps 56% and throws away the left and right edges - **always the same
edges**. When the speaker stands off-centre, or a screen recording's content
sits in a column, the crop removes the thing the clip is about, and QC cannot
see it: the frame is exactly the size that was planned.

So the picture is measured and the crop is placed there instead. Not with a face
detector - OpenCV 5 no longer ships the Haar cascades, its successor wants a
model fetched at runtime, and the alternatives are a 44MB wheel plus a licence
somebody has to read, all of it into a container that holds FFmpeg and nothing
else that looks at pixels. Instead FFmpeg decodes the span to 64-pixel-wide
greyscale frames, two a second, and per column adds up **motion** (the
difference from the previous frame) and **detail** (the difference from the
neighbouring column). Pure Python reads 2,304 bytes a frame; there is no new
dependency, and a twelve-second span is measured in 156ms.

Three things make the answer usable rather than merely available:

- **A sliding window, not a centroid.** The question is "which window of the
  crop's own width holds the most of this", because the centroid of two
  speakers at opposite edges is the gap between them - the one place a crop must
  not go.
- **The centre is the energy inside that window, not the window itself.** A
  subject narrower than the crop leaves the window under-determined, and taking
  the first tied placement pins the subject against the frame edge. Measured:
  the window answered 0.734 where the subject was at 0.800.
- **A frame can say it does not know.** `share` is the winning window's energy
  *above an even spread*, so a uniformly busy frame scores zero, and the planner
  reads zero as "leave the crop alone". Unless half a cut's frames have an
  opinion, no path is produced at all and the crop is centred exactly as before.

`cros.core.render.framing` turns samples into a path, and almost every rule in
it is about **not moving**: a crop that follows a measurement frame by frame is
worse than one that never moves, because on a phone it reads as a fault in the
video rather than as camera work. The subject has to be more than 8% of the
width away, has to stay there for 0.8s, and the move then eases over 0.5s -
beginning where the drift began rather than where it was confirmed, or the crop
is behind the subject by exactly the settling time.

`TemplateSpec.follow_picture` is **off by default, and it shipped on.** The
argument for on was that the measurement declines when it has no clear opinion,
so the worst case was the centred crop CROS already produced. Rendering a real
clip showed the hole in that argument.

On the operator's own footage — a produced interview, with screen-shared
newspaper articles, b-roll and cutaways — the measurement had a clear opinion on
almost every frame and it was the wrong one. It found the headline, the pot
plant, the moving arm. On one cut the crop sat on a blank wall while the centred
crop of the same instant held a face.

The measurement is not broken. It answers what it is asked — where the picture
is busiest — and that is only a proxy for "where the speaker is" on footage that
is one person talking. Which makes the failure silent by construction: the clip
renders, QC passes, the subject is out of frame. So it is asked for rather than
assumed: on for a plain talking head, off for anything cut, shared or
composited. Measuring faces instead would be a second `SalienceScanner`, and the
port is there for it.

It is skipped entirely, rather than run and discarded, whenever the template
does not ask for it or crops nothing horizontally.

### `crop`'s `eval` option exists on one of our two FFmpegs

The crop's `x` is an expression in `t`, and whether it re-evaluates per frame
differs between the container's FFmpeg 5.1 and a developer's 9.0. On 5.1 the
`eval=frame` option exists and is **required** - without it the path collapses
to its value at `t=0`, which is a still crop in the right place that renders
fine and passes QC. On 9.0 the option was **removed**, expressions are per-frame
now, and passing it fails the whole render.

Either default is silently or loudly wrong on the other build, so the binary is
asked once - `ffmpeg -h filter=crop` - and the answer cached. It is the second
time this project has been caught by that version gap; the first cost a
five-cut edit rendered at 70s instead of 40s.

### Some footage arrives with its words already in the picture

Burning captions over it puts two sets on one frame, and the second disagrees
with the first: it comes from a transcript of the same speech rather than from
the same person. No probe can detect this — burned subtitles are pixels — so it
is recorded once, by a person, on the asset:

```bash
python -m cros.cli.assets --subtitled <asset-id>
```

It is a property of the file rather than of the template, because a template is
used across many assets and is right about most of them. Captions are **left
off, never refused**: the clip is publishable with the words the footage has,
and the plan discloses the decision as `source_carries_subtitles`. On an edit
they come off only when every piece carries its own — a montage mixing subtitled
and clean footage keeps them, and the cue builder omits the subtitled pieces, so
the words appear exactly where they are missing.

### An advertiser's brief is not cp1252

The CLI prints briefs, and briefs are written in word processors: en dashes,
curly quotes, the occasional emoji. A Windows console encodes cp1252, so the
second real brief to reach `cli.review --show` killed it a third of the way down
its own clause list — losing, among the ones never printed, the pinned comment
the brief makes a condition of payout. A crash after the eleventh of fifteen
looks on a terminal exactly like a brief with eleven clauses.

`cros.cli.__init__` reconfigures stdout and stderr to UTF-8 with
`errors="replace"` on import, which is the one place every `python -m
cros.cli.<name>` passes through. A character the console cannot draw costs that
character, never the sentence around it and never the rest of the list.

### Idempotency keys are derived, never generated

A random key protects nothing, because a retry generates a different one. Keys
are derived from business identity — `sha256(clip + account + platform)` — so a
retry computes the same value, hits the unique constraint, and returns the
existing outcome. The database arbitrates, not the application.

### No fabricated numbers

Risk is ordinal (`LOW / MEDIUM / HIGH / BLOCKED`) plus contributing factors,
never a probability. Confidence is `NO_DATA / LOW / MEDIUM / HIGH` and always
reported with its observation count. A moment's score is a ranking key over one
asset's candidates, and every line that prints one says so.

A single operator produces tens of clips per month. "Ban risk: 3%" or
"Confidence: 84%" derived from that sample would be theatre, and the system
forbids itself from printing either.

The economic engine is the same rule applied to money. It publishes cost per
clip and break-even views, because both are arithmetic on a price table and the
brief's own rate; it publishes expected value as `UNKNOWN` until real posts
exist, because that would need a forecast. Where a figure cannot be derived, the
answer is `None` plus a factor naming what was missing — an unstated posting cap
yields "capacity unknown", never "unlimited", and a production type with no
recipe is "unpriceable", never "free".

### Fail closed

If the kill switch cannot be read, critical work is **blocked**, not permitted.
If a gate is unavailable, the campaign does not advance. If an account's state
is unknown, it is not eligible. An unknown safety state is not a safe one.

---

## Operations

### Running somewhere that is always on

Everything CROS does by itself happens only while the machine it is on is
running, and a laptop is not. **[`DEPLOY.md`](DEPLOY.md)** moves the always-on
half to a Hetzner CAX11 — 2 ARM cores, 4 GB, ~3.80 EUR/month — with
`scripts/deploy.sh` and `docker-compose.prod.yml`. The size is measured, not
chosen: the whole stack idles at 1.0 GB of RAM and 2.8 GB of disk, and the host
costs less than the model calls it makes (~7 USD/month once discovery runs
around the clock).

Three properties are worth knowing without opening it. **Nothing is exposed to
the internet**: the API keeps its `127.0.0.1` bind and reaches a phone through
`tailscale serve`, which is what lets the dashboard go on having no password.
**Transcription stays on the laptop**, because the image has never shipped
faster-whisper — so briefs arrive, gates run, clips publish and posts get
measured with nobody at the keyboard, while new footage waits for the laptop.
And that last part needs a route back in: `docker-compose.tailnet.yml` publishes
Postgres and MinIO to the tailnet address alone, because on the server they
publish nothing at all and `cli.assets --advance` is a client of both.

### What needs you, and what has broken

Two questions, two commands, and the second did not exist until 2026-09-07:

```
/waiting     decisions only you can take, and how long they have waited
/broken      everything that stopped and is waiting on nobody
/attention   both, in one message - the same text the nudge sends by itself
```

**They are different kinds of news and they are kept apart.** A waiting line
names the command that *clears* it; a broken line names the command that
*shows* it. Nothing in the second list is cleared by pressing anything, and
offering a button that only marked a failure as seen would turn a fault into a
chore.

The digest goes out by itself when `CROS_NUDGE_ENABLED=true`, at most as often
as what it would say changes. Eight things reach it:

| Bucket | What it means |
|---|---|
| `sources` | a way in has stopped working |
| `assets` | ingestion or transcription failed |
| `clips` | a clip failed QC, or failed to upload |
| `posts` | the platform refused a post |
| `submissions` | the campaign rejected the work |
| `payouts` | money is missing or disputed |
| `accounts` | a channel is in quarantine |

**`sources` is first because it is the only one that is an absence.** Every
other bucket counts rows somebody can go and look at. A campaign source that
has stopped letting anything through produces *no rows at all*, and an empty
campaigns table is indistinguishable from a quiet week. That is not
hypothetical: the first poll after the source registry learned to hold both
sources reported that Google had been refusing the Drive refresh token, for an
unknown number of days, in silence.

### The money, on one page

```
http://127.0.0.1:8000/dashboard        the page
http://127.0.0.1:8000/dashboard.json   the same numbers, for anything else
```

Spent, received, outstanding, net, credited views and cost per thousand views,
then one row per campaign, biggest net loss first — with the two attention
panels above the table, so the page answers "is this making money" and "does
anything need me" in one screen.

**Loopback only, and it has no authentication.** That is the same posture the
rest of the API takes, and it is deliberate: the compose file binds port 8000
to `127.0.0.1`. This page carries advertiser names and amounts, so **if the
service is ever published wider it needs auth before it needs anything else.**

Three rules keep the numbers honest, and each one is a test:

* **An estimate is not a receipt.** `costs` carries `amount_estimated` and
  `amount_actual`, and the page keeps them apart; a row resting on an estimate
  is marked `*`.
* **`Expected` is a claim, not income.** It is what a brief's own terms owe
  against the views on file, and it never counts towards `Net`.
* **A dash is not a zero.** A campaign nobody has measured shows `—`; a post
  measured at zero shows `0`.

### Two ways in, not one

`poll_source` polls **every** configured source. The registry held exactly one
until 2026-09-07, and Drive won: an operator who had set up a folder *and* a
mailbox was having the mailbox silently ignored — announced once at INFO at
start-up, and nowhere anybody looks when asking why a brief never arrived.

That mattered more than it looked. The mailbox is the only ingress a campaign
platform can reach **without anybody's written consent** — the platform sends
its own notifications to an address the operator owns — and it was the half
that was off. Reading a platform's listing pages still requires a `FetchGrant`
and still reads nothing without one; see "Discovery is manual by default".

A source that fails no longer costs the others their poll, and its failure is
recorded and counted rather than logged and forgotten.

### Kill switch

```python
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch

PostgresKillSwitch().activate(reason="Suspicious account activity", actor="khalil")
PostgresKillSwitch().deactivate(reason="Resolved", actor="khalil")
```

Stored in Postgres, so it survives a Redis flush, a restart and a rebuild.
Checked at **execution** time by every critical task — work queued before the
switch was thrown still refuses to run. Release is always an explicit human act;
nothing re-enables the system on a timer or on recovery.

`POST /board/switch` throws it and releases it, with `{"active": ..., "reason":
...}`. Both directions require a reason, which is recorded against the operator
who gave it. It was `/kill` and `/resume` on Telegram until 2026-09-29; the
route replaced the commands the same day they were deleted, because a switch
`/status` can read and nothing can throw is not an emergency stop.

### Backups

Automatic: the `backup` service dumps daily (weekly copy on Sundays), keeping
7 daily and 4 weekly, to **`CROS_BACKUP_PATH` on the host** — and the one rule
about that path is that it must not be this machine's own disk.

It was a Docker volume until 2026-09-04, under a comment reading "separate
volume from postgres-data on purpose: a backup living on the volume it protects
is not a backup." The reasoning was right and stopped one level too early. A
separate volume on the same SSD dies with it, so the database and every backup
of it were one disk failure apart — and the backups made that look survivable,
which is worse than having none.

There is no default. The stack refuses to start without the path, like it
refuses to start without a database password: the dangerous setting is the one
nobody had to choose. An external drive, a NAS or a synced folder all work, and
a synced folder is safe mid-write — the dump is written under an
`.in-progress-` name and renamed only after `pg_dump` succeeds and the file is
checked for a plausible size, so a sync client never uploads a half-written file
under a name that looks valid.

**The object store is backed up too**, by a second service: `backup-media`
mirrors the bucket to `CROS_BACKUP_PATH/media` on the same interval. Two
services rather than two scripts in one, because the first is a `postgres` image
holding `pg_dump` and this one needs `mc`, and no image carries both.

```bash
# manual mirror
docker compose exec backup-media /bin/sh /scripts/backup_media.sh

# restore — the same command, the other way round
docker compose exec backup-media mc mirror /backups/media cros/cros-media
```

It mirrors over the S3 API rather than copying MinIO's data directory. That
directory is MinIO's own on-disk format: restoring it means restoring a
*specific server version's* layout, with the server stopped, and hoping the
format has not moved since. The mirror is the objects themselves, in a plain
tree — readable by anything, and restorable by the line above.

**Nothing is ever deleted from the mirror**, and that is safe because of a
property of the system rather than an assumption about it: `StorageProvider`
declares `delete` and no code path calls it, and every key is scoped by a UUID,
so no key is written twice either. The store is append-only in practice, which
leaves a mirror nothing to propagate and nothing to lose. If that ever changes,
`scripts/backup_media.sh` is where it is written down.

**If the destination fills up, the half to drop is not the obvious one.**
`CROS_BACKUP_MEDIA_EXCLUDE=clips/*` is the safe exclusion: a clip is re-rendered
from a plan, and the plans are in PostgreSQL, which is dumped beside this.
`assets/*` is source footage, fetched once from a brief's own links, and those
links go dead. Excluding assets would make the database restorable and the
campaigns unrebuildable.

```bash
# manual backup
docker compose exec backup /bin/sh /scripts/backup.sh

# restore into a NEW database (never over the live one)
docker compose exec backup /bin/sh /scripts/restore.sh /backups/daily/cros-<ts>.dump

# verify the round trip — run this in CI
docker compose exec backup /bin/sh /scripts/test_restore.sh
```

`test_restore.sh` dumps, restores into a scratch database, asserts the table
count **and** that the append-only trigger survived, then cleans up. A backup
that has never been restored is a hypothesis, not a backup.

### Logs

Structured JSON on stdout, with a `correlation_id` propagated from HTTP request
→ Celery task → provider call → audit event.

```bash
docker compose logs -f worker | grep '"level":"error"'
```

Every record passes through redaction before rendering — including records from
third-party libraries, which is exactly where an unexpected token shows up.

---

## Development

```bash
python -m venv .venv
.venv/bin/pip install -e ".[dev]"        # Windows: .venv\Scripts\pip
```

### Tests

```bash
pytest                        # unit, contract, security, architecture — no infra needed
pytest -m unit
pytest -m security
pytest --cov=cros.core        # domain coverage gate: 90%
```

Integration tests need a migrated PostgreSQL and are **skipped** without one.
They also need one **of their own**: the suite commits rows and reads the
accounts and campaigns already on file, so pointed at a working database it
corrupts both that data and its own verdicts — linking one real YouTube channel
turned nine passing tests red on a working tree nobody had touched. conftest
refuses a database whose name does not look like a test database, on the command
line rather than three minutes into the run.

The committed stack publishes no database port either, so the suite — which runs
from the host venv, not a container — needs a local override to reach it. Bind it
to loopback and keep it out of git:

```yaml
# docker-compose.override.yml   (gitignored; compose loads it automatically)
services:
  postgres:
    ports:
      - "127.0.0.1:5432:5432"
```

The schema is applied by Alembic, never by `create_all`, and conftest expects it
to already exist — so migrate once against a fresh volume:

```bash
docker compose exec postgres psql -U cros -d postgres \
    -c "CREATE DATABASE cros_test OWNER cros;"

# 127.0.0.1, not localhost: the override publishes the port on IPv4 only, and
# localhost resolves to ::1 first, so psycopg waits on IPv6 and the command
# looks like it is hanging rather than failing.
export CROS_DATABASE_URL="postgresql+psycopg://cros:<pw>@127.0.0.1:5432/cros_test"
alembic upgrade head

export CROS_TEST_DATABASE_URL="$CROS_DATABASE_URL"
pytest -m integration
```

On Windows, `scripts\check.ps1` runs all of it — ruff, mypy and the full suite
against the right database — and `-Setup` creates and migrates `cros_test` the
first time.

Current state: **2277 tests, no failures and no skips with PostgreSQL; 97% branch
coverage on `cros.core` against a 90% gate.**

| Marker | What it proves |
|---|---|
| `unit` | Domain logic. Transition tables are checked over the **full cartesian product**, not a sample — as is the ethical gate's deterministic × model verdict matrix. |
| `contract` | Every port, one suite. `LLMBriefParser`/`FakeBriefParser` and `HttpMediaFetcher`/`FakeMediaFetcher` are each held to identical assertions. |
| `integration` | Append-only trigger, transitions, idempotency, kill-switch persistence, and both pipelines — campaign and content — end to end. |
| `security` | Redaction, SSRF, address pinning and redirect revalidation in the fetcher, kill-switch guard, fail-closed behaviour. |
| `architecture` | The domain imports no infrastructure and nothing outside an explicit allowlist; no `create_all` anywhere. |

### Migrations

```bash
alembic revision --autogenerate -m "description"
alembic upgrade head
alembic downgrade -1
```

Alembic is the **only** source of schema truth. `Base.metadata.create_all` is
banned and a test enforces it — a test helper that creates tables directly is
how a schema silently diverges from its migrations.

### Lint and types

```bash
ruff check src tests
ruff format src tests
mypy src
```

---

## Configuration

All configuration is environment variables (`.env`, git-ignored). No secret is
ever hardcoded. Secrets are typed `SecretStr`, so an accidental `repr()` renders
`**********`.

| Variable | Purpose |
|---|---|
| `CROS_DATABASE_URL` | PostgreSQL DSN (`postgresql+psycopg://`) |
| `CROS_REDIS_URL` | Celery broker. **Never a source of truth.** |
| `CROS_S3_ENDPOINT` / `_ACCESS_KEY` / `_SECRET_KEY` / `_BUCKET` | Object storage |
| `CROS_S3_PUBLIC_ENDPOINT` | The address **operator-facing** presigned links are signed against, when it differs from the one above. In the container stack it does. |
| `CROS_CREDENTIAL_ENCRYPTION_KEY` | Fernet key for stored OAuth tokens |
| `CROS_CONTROL_OPERATOR_IDS` | Who may decide things, and the name an audit row carries. Comma-separated. **Empty = nobody authorised.** |
| `CROS_CONTROL_ACTION_TTL_SECONDS` | How long a button stays pressable. Default 3600. |
| `CROS_LOG_LEVEL` / `CROS_LOG_FORMAT` | `INFO`, `json` \| `console` |

---

## Schema

21 tables: the 15 the specification mandates, plus 5 the V7 review added
because the original list could not support the behaviour required elsewhere,
plus `campaign_scores` from M2 — the ranked list has to be queryable, and
`events` is evidence rather than a query surface.

```
campaigns · campaign_rules · ethical_reviews · campaign_scores⁶
assets · transcripts · moments · templates · clips
accounts · account_credentials¹ · rate_limit_state² · posts
metrics · submissions · payouts · costs
events · telegram_actions³ · system_flags⁴ · idempotency_records⁵
```

¹ OAuth tokens had nowhere to live · ² per-account posting limits were
unenforceable · ³ replay-proof one-shot callback tokens · ⁴ durable kill switch
· ⁵ generic operation dedup · ⁶ append-only economic scores, so re-pricing never
erases the score a past decision was taken under

Conventions: UUIDv7 primary keys (time-ordered, index-friendly); `timestamptz`
everywhere; states as `VARCHAR` + `CHECK` generated from the domain enums, never
a native Postgres `ENUM` (altering one cannot run inside a transaction).

---

## Human gates

Two decisions are **never** automated:

**Joining a campaign** — even where an API exists.

```
RECOMMENDED → [APPROVE] → MANUAL_JOIN_REQUIRED → you join → [I JOINED] → ACTIVE
```

**Publishing a video** — and it is two human acts, not one.

```
QC_PENDING → VIDEO_REVIEW_REQUIRED → [APPROVE] → HUMAN_APPROVED
           → --prepare (a person posts it) → PUBLISH_PENDING
           → --confirm <url> → PUBLISHED
```

The first is visual review: a machine never leaves `VIDEO_REVIEW_REQUIRED`,
because QC checks the file against its plan and not whether the clip is any
good. The second is the publication itself, which today is assisted — CROS
prepares the package and a human posts it, then pastes back the URL. Nothing
reaches `PUBLISHED` without that URL.

Control-plane buttons carry only an opaque `action_id` pointing at a
`telegram_actions` row holding the expected state and an expiry. Consumption is
`UPDATE ... WHERE consumed_at IS NULL`; zero rows means already pressed. One
mechanism answers double-click, replay and stale scrollback.

---

## Licence

Proprietary. Personal use.
