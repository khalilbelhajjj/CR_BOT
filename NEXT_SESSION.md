# Resume here

**M0, M1, M2 and M5 are complete and verified.** Nothing is half-finished. 779
tests pass with no infrastructure, 876 with PostgreSQL, `ruff` and `mypy` are
clean on 101 files, and branch coverage on `cros.core` is 97.4% against a 90%
gate.

**M3 (assets, transcription, moments, indexing) is next** — the milestone order
returns to normal now that the operator has an interface.

## Restart in 4 commands

```powershell
cd C:\CR_BOT
copy .env.example .env          # set POSTGRES_PASSWORD and MINIO_ROOT_PASSWORD
docker compose up -d
curl http://127.0.0.1:8000/ready
```

Verifying the suite needs two things a fresh clone does not have, and both bit
this session:

1. **`docker-compose.override.yml`** — the committed stack publishes no database
   port, and the suite runs from the host venv. It is gitignored, so it does not
   survive a clone; recreate it:

   ```yaml
   services:
     postgres:
       ports:
         - "127.0.0.1:5432:5432"
   ```

2. **Migrations.** Conftest expects the schema to exist and does not create it
   (SPEC 12 — never `create_all`). Against a fresh volume:

   ```powershell
   $env:CROS_DATABASE_URL="postgresql+psycopg://cros:<pw>@localhost:5432/cros"
   .venv\Scripts\python.exe -m alembic upgrade head
   ```

Then:

```powershell
.venv\Scripts\python.exe -m pytest                # 779 passing, 97 skipped

$env:CROS_TEST_DATABASE_URL="postgresql+psycopg://cros:<pw>@localhost:5432/cros"
.venv\Scripts\python.exe -m pytest                # 876 passing, 0 skipped
.venv\Scripts\python.exe -m ruff check src tests migrations
.venv\Scripts\python.exe -m mypy src
```

The operator's way in:

```powershell
.venv\Scripts\python.exe -m cros.cli.control --check   # token + allowlist, then exit
.venv\Scripts\python.exe -m cros.cli.control           # poll loop
.venv\Scripts\python.exe -m cros.cli.score --all --dry-run
```

`--check` needs a real bot token from @BotFather and your numeric user id. With
neither set it exits 2 with a usable message, which is the fail-closed path and
is what `restart: on-failure:3` surfaces in `docker compose ps`.

---

## What M5 built

```
RECOMMENDED ──approve──→ HUMAN_APPROVED → MANUAL_JOIN_REQUIRED ──joined──→ ACTIVE
REVIEW_REQUIRED ──rerun_gates──→ ETHICAL_REVIEW
                ──reparse────→ DEDUPED
```

| Component | Where |
|---|---|
| The action vocabulary, as data | `core/control/actions.py` |
| The press: authorise → kill switch → consume → transition → commit | `control/service.py` |
| Cards, keyboards, the queue | `control/render.py`, `control/views.py` |
| Queueing pipeline work after a press | `control/dispatch.py` |
| One-shot, replay-proof tokens | `postgres/actions.py` (table shipped in M0) |
| Bot API client, notification provider, poll loop | `infrastructure/telegram/` |
| Walking a campaign as far as it can go | `workers/pipeline.py` |
| The operator's way in | `cli/control.py` |

**No migration was needed.** `telegram_actions` shipped in the initial schema
`086228c1a042`, and `compare_metadata` still reports zero drift.

### The invariants M5 added

1. **The button is not the decision.** `callback_data` carries a row id and
   nothing else. Which entity, which action and which state it is valid from
   live in `telegram_actions`. Nothing an operator's phone sends can name a
   target state, so nothing it sends can invent a transition.
2. **A press happens at most once.** `UPDATE … WHERE consumed_at IS NULL`.
   Double-click, replay and a button in yesterday's scrollback are one
   mechanism, not three.
3. **A stale button refuses against the state it was rendered for**, passed as
   `expected_from` — not against whatever the campaign is in when the press
   lands. The token is spent either way: a stale button must not become
   pressable again by failing.
4. **A human can never upgrade uncertainty into approval.** No action leads from
   `REVIEW_REQUIRED` past the gates (SPEC 5.3). The vocabulary offers no such
   action and the machine would refuse it if it did. A unit test walks every
   spec and asserts its transition is legal.
5. **The kill switch is checked only for actions that move a campaign forward.**
   Parking or discarding one still works with the system stopped — otherwise a
   kill switch would trap campaigns rather than stop work.
6. **Commit, then talk to the network.** Stripping the old keyboard and
   dispatching the pipeline both happen after the transaction, so no HTTP call
   is made with a row lock held.

### Decisions taken during M5, worth not relitigating

- **`httpx` over `python-telegram-bot`.** The Bot API is JSON over HTTPS and
  CROS uses six of its methods, so the adapter is smaller than the framework's
  configuration would be — and an async framework inside a synchronous worker is
  a second event loop nobody asked for. `httpx` moved from `dev` to runtime
  dependencies.
- **`REVIEW_REQUIRED → DEDUPED` was added to the state machine**, closing known
  gap #2. Re-entry stays at or *before* the first gate, never after it, so the
  SPEC 5.4 bypass (`REVIEW_REQUIRED → ELIGIBILITY_CHECK → SCORING`, reaching the
  economic engine without an ethical gate) stays closed. `DEDUPED` reaches
  `SCORING` only by way of `PARSED` and all four gates.
- **`resume_ethical_review` was split out of `ethical_review_campaign`.** A
  campaign released from review lands *inside* the gate, so the entry transition
  has already happened and re-running it would be refused. Same function serves
  a crash between the two transitions.
- **The risk gate refuses rather than guesses.** `pipeline.configure_publishing`
  must be called explicitly. Unset, the walk stops at `RISK_REVIEW` and says
  why. Passing `OFFICIAL_API` would fabricate a capability; passing
  `UNSUPPORTED` would record a permanent rejection because a milestone has not
  shipped. M6 owns that call.

### Two bugs found and fixed this session

- **`CROS_TELEGRAM_ALLOWED_USER_IDS=` killed the process at import.**
  pydantic-settings JSON-decodes collection fields in the env and dotenv sources
  *before* validators run, so the empty value `.env.example` ships raised
  `SettingsError` instead of parsing to "nobody". Fail-closed had become
  fail-to-start. Fixed with `NoDecode` on the field. Every existing test passed
  the value as a kwarg, which goes through the init source and never decodes —
  which is exactly why it slipped through; the regression tests use a real
  dotenv file and a real env var.
- **`test_spend_and_scores.py` hardcoded `NOW = 2026-08-16`** and began failing
  the next midnight UTC: a spend recorded "now" had drifted past the "tomorrow"
  window meant to exclude it. It now uses the real clock, because the rows it
  totals are stamped by the database's real clock. `MIDNIGHT` zeroes seconds and
  microseconds too.

---

## Known gaps, in the order they will bite

1. **`cleared_types` is still not persisted** (open since M1). The LegalGate
   computes exactly which production types rights have cleared and it survives
   only in the `LEGAL_REVIEWED` event payload. So `score_campaign` prices over
   the types the *brief* permits, a superset, and `pipeline._brief_types` feeds
   the risk gate the same superset. It errs safe — assessing more types can only
   raise a risk level — but a type the brief allows and rights do not cover can
   still win `best_of`. Fix: a `cleared_content_types` JSONB column on
   `campaign_rules`, read in `_score_context` and in `_brief_types`.
2. **Nothing sweeps on a schedule.** `pipeline.advance` walks one campaign
   because a human asked; no timer calls it. A campaign whose step raised sits
   in whatever state the failure left until someone looks. Deliberate for now —
   a sweeper that retries a gate that just refused is a way to spend money on
   the same refusal repeatedly — but it is the obvious next orchestration piece.
3. **`observation_count` is always 0** until M6/M7 record real posts, so every
   score reports EV as `UNKNOWN`. The EV code path is built and tested anyway.
4. **The recipe quantities are stated, not measured.** A wrong recipe shifts
   every score in the same direction, invisibly. The `costs.amount_estimated` vs
   `amount_actual` split is what will correct them (V7 #7) — re-check against
   real `costs` rows as soon as M3/M4 produce any.
5. **`PayoutModel.TIERED` is unmodellable.** `PayoutTerms` has one rate and no
   tier table, so a ladder is refused rather than mispriced as flat.
6. **AI UGC still does not fit the `$0.50` per-clip ceiling** (TYPE E costs
   `0.523750`). `test_ai_ugc_does_not_fit_the_shipped_ceiling` fails the moment
   the ceiling is raised past it — the intended signal, not a nuisance.

---

## Still open: the questions the decision layers did not need

| # | Question | Blocks |
|---|---|---|
| 1 | Which campaign platforms first? | Discovery adapters |
| 2 | Their official APIs, or only pages/briefs? | **Whether discovery can be automatic at all** |
| 3 | Which publishing platforms? | M6 |
| 4 | Which official API access do you hold? | **Whether distribution can be automatic at all**, and `configure_publishing` |
| 5 | Which LLM provider? | One adapter file; nothing else |
| 6 | Maximum AI/cloud budget per clip? | Answered — `0.50`/clip, `5.00`/day. Revisit for TYPE E. |
| 7 | How many accounts per platform? | Allocation *data* |
| 8 | Their age and approximate audience? | Eligibility *data* |
| 9 | Local or rented GPU? *(GTX 1660 Ti, 6 GB — enough for faster-whisper `medium` in int8; `large-v3` will be tight)* | **M3, which is next** |
| 10 | Maximum daily infrastructure budget? | Answered — `5.00` |
| 11 | Maximum posts per account per day? | M6 rate limits; bounds `capacity_posts` today |
| 12 | Extra categories to ban? | Edit the YAML; bump `policy_version`. No code. |

**Q9 now matters most** — it is the one M3 needs. Q2 and Q4 remain the largest
open variables overall.

**Q5 is still the cheapest unblock and still what limits the demo.** Scoring
needs no provider, but *reaching* `SCORING` needs `parse_campaign` and
`ethical_review_campaign`, which need an `LLMClient` adapter that does not exist
(`configure_providers` is never called anywhere in `src/`). Until it lands, a
campaign is walked to `SCORING` by the integration suite's fake-LLM path rather
than by a real ingest — so the control plane has been exercised against seeded
campaigns, not against one that arrived on its own. Write one adapter in
`infrastructure/providers/`, wire it through `campaign_tasks.configure_providers`
at start-up, and add it to the parameter list in
`tests/contract/test_port_contracts.py`. No gate changes.

---

## Environment notes

- Local venv at `.venv` (Python 3.11.4), project installed editable.
- Docker 28.5.1 / Compose v2.40. Docker Desktop must be running before
  `docker compose` does anything.
- FFmpeg is **not** on the host — it lives in the container image only. This
  becomes a live problem in M3.
- Both policy YAMLs ship via `[tool.setuptools.package-data]`
  (`cros = ["core/policies/*.yaml"]`). A wheel built without them starts and
  then fails on the first review or the first score.
- `.env` and `docker-compose.override.yml` are both gitignored and both are
  needed locally. Neither survives a clone.
- Git repository initialised; M0–M2 is one commit, M5 is the second.
