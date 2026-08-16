# Resume here

**M0, M1 and M2 are complete and verified.** Nothing is half-finished. 691 tests
pass with no infrastructure, 757 with PostgreSQL, `ruff` and `mypy` are clean on
86 files, and branch coverage on `cros.core` is 96.9% against a 90% gate.

**M5 (the Telegram control plane) is next**, per the README's ordering: it runs
ahead of M3/M4 because a campaign now reaches `RECOMMENDED` and stops there
waiting for a human, and today the only way to see it is a CLI.

## Restart in 3 commands

```bash
cd C:\CR_BOT
copy .env.example .env          # set POSTGRES_PASSWORD and MINIO_ROOT_PASSWORD
docker compose up -d
```

Verify: `curl http://127.0.0.1:8000/ready`

```powershell
.venv\Scripts\python.exe -m pytest -q          # 691 passing, 66 integration skipped

$env:CROS_TEST_DATABASE_URL="postgresql+psycopg://cros:<pw>@localhost:5432/cros"
.venv\Scripts\python.exe -m pytest -q          # 757 passing
.venv\Scripts\python.exe -m ruff check src tests migrations
.venv\Scripts\python.exe -m mypy src
```

See the whole engine work end to end:

```powershell
.venv\Scripts\python.exe -m cros.cli.score --all --dry-run
```

---

## What M2 built

```
SCORING → RECOMMENDED | ABANDONED | REVIEW_REQUIRED
```

| Component | Where |
|---|---|
| Price table, recipes, budgets, thresholds | `core/policies/economic_policy.yaml` + `economic_loader.py` |
| The engine — cost, break-even, saturation, capacity, EV | `core/economics/engine.py` |
| Value objects, `payload()` / `explain()` | `core/economics/models.py` |
| Ranking, shared with M5's future queue | `core/economics/ranking.py` |
| `campaign_scores` (append-only) | `postgres/models.py` + migration `7c4e1b9a52d3` |
| `ScoreStore`, `costs.spend_since` | `postgres/scores.py`, `postgres/costs.py` |
| The task | `workers/campaign_tasks.py::score_campaign` |
| The operator's way in | `cli/score.py` |

Migration `7c4e1b9a52d3` was verified upgrade → downgrade → upgrade with a
campaign and a score present, and `compare_metadata` reports zero drift between
the ORM and the migrated schema.

### The four invariants M2 added

1. **A policy number can be moved; a brief cannot.** Everything concluded from a
   ceiling in `economic_policy.yaml` is a `REFUSAL` → `REVIEW_REQUIRED`, because
   the operator may want to move the ceiling. Only arithmetic on the brief — a
   rate below cost, a per-creator cap that cannot pay for one clip, a deadline
   already past — is a `REJECTION` → the terminal `ABANDONED`. This is what
   keeps `ABANDONED` from becoming where campaigns go to die of a config choice.
2. **A rejection outranks a refusal.** A passed deadline is not made doable by a
   human looking at it, so certainty wins over "ask someone".
3. **Absence is never a number.** `None` and `0` are different answers and both
   are real: `capacity_posts = 0` is "the budget is spent today",
   `capacity_posts = None` is "no posting rate is stated anywhere". Same for
   `cost_per_clip = None` ("unpriceable", not "free") and `pool_total` absent
   (`SaturationLevel.UNKNOWN`, never `LOW`).
4. **Break-even is a threshold, never a forecast.** Every `explain()` line says
   so, and there is an integration test asserting the phrase reaches the audit
   trail.

### Two decisions taken during M2, worth not relitigating

- **`min_margin_per_unit: "0.25"`** was added to `thresholds`. Without it a
  margin of one millionth of a dollar counts as viable because it is
  arithmetically positive. It parks rather than abandons, because a floor is a
  preference (invariant 1).
- **AI UGC still does not fit the `$0.50` per-clip ceiling.** TYPE E costs
  `0.523750`; hosted voice and avatar rendering dominate it. TYPE E campaigns
  are therefore refused with `cost_ceiling_exceeded` → `REVIEW_REQUIRED` until
  the ceiling rises or the rendering price falls. This is asserted deliberately
  in `test_ai_ugc_does_not_fit_the_shipped_ceiling`, which fails the moment the
  ceiling is raised past it — that is the intended signal, not a nuisance. The
  other four content types fit comfortably.

### Deviations from the M2 plan, and why

- **`campaign_scores.cost_per_clip` is nullable**, which the plan did not
  specify. A content type with no recipe is unpriceable and the refusal is still
  worth recording; storing `0.00` would make an unpriced clip look free.
- **`ScoreVerdict` lives in `core/domain/enums.py`**, beside `Verdict` and
  `SaturationLevel`, because `postgres/models.py` needs it for `enum_check`.
- **One event type, `CAMPAIGN_SCORED`, for all three outcomes**, matching how
  the four M1 gates each use one event type. `CAMPAIGN_RECOMMENDED` stays
  unused and is available to M5's approval step.
- **`factors` is a JSON array**, not an object: the order is the order the
  engine reached its conclusions in, which is how the explanation reads.

---

## Known gaps, in the order they will bite

1. **`cleared_types` is still not persisted** (found while planning M2, still
   true). The LegalGate computes exactly which production types rights have
   cleared, and it survives only in the `LEGAL_REVIEWED` event payload. So
   `score_campaign` prices over the types the *brief* permits, which is a
   superset, and a type the brief allows but rights do not cover could win
   `best_of`. Fix: a `cleared_content_types` JSONB column on `campaign_rules`,
   read in `_score_context`. Documented in `score_campaign`'s docstring.
2. **A parked campaign is never re-parsed.** `REVIEW_REQUIRED → ETHICAL_REVIEW`
   skips `parse_campaign`, so a campaign parked for an unquantified payout
   re-runs every gate on the same spec and gets parked again. A human who fixes
   a brief has no way to trigger a re-parse. M5 needs a "re-parse" action.
3. **Nothing orchestrates itself.** Zero `.delay(`/`apply_async`/`chain(` in the
   repo. The CLI is what drives scoring. A sweeper over `state = 'SCORING'` is
   M5's job or later, and M2 deliberately did not smuggle one in.
4. **`observation_count` is always 0** until M6/M7 record real posts, so every
   score reports EV as `UNKNOWN`. The EV code path is built and tested anyway,
   so M7 does not land against untested arithmetic.
5. **The recipe quantities are stated, not measured.** A wrong recipe shifts
   every score in the same direction, invisibly. The `costs.amount_estimated` vs
   `amount_actual` split is what will eventually correct them (V7 #7) — re-check
   against real `costs` rows as soon as M3/M4 produce any.
6. **`PayoutModel.TIERED` is unmodellable.** `PayoutTerms` has one rate and no
   tier table, so a ladder is refused rather than mispriced as flat. Adding
   tiers to `PayoutTerms` is a follow-up, not M2.

---

## Still open: the questions the decision layers did not need

These block the *adapters*, not the logic. M0–M2 are decision logic behind
ports, which is why they could be built without answers.

| # | Question | Blocks |
|---|---|---|
| 1 | Which campaign platforms first? | Discovery adapters |
| 2 | Their official APIs, or only pages/briefs? | **Whether discovery can be automatic at all** |
| 3 | Which publishing platforms? | M6 |
| 4 | Which official API access do you hold? | **Whether distribution can be automatic at all** |
| 5 | Which LLM provider? | One adapter file; nothing else |
| 6 | Maximum AI/cloud budget per clip? | Answered by `economic_policy.yaml` — `0.50`/clip, `5.00`/day. Revisit for TYPE E. |
| 7 | How many accounts per platform? | Allocation *data*; the engine takes it as input |
| 8 | Their age and approximate audience? | Eligibility *data*, not the engine |
| 9 | Local or rented GPU? *(detected: GTX 1660 Ti, 6 GB — enough for faster-whisper `medium` in int8; `large-v3` will be tight)* | M3 |
| 10 | Maximum daily infrastructure budget? | Answered: `max_daily_infrastructure_cost: "5.00"` |
| 11 | Maximum posts per account per day? | M6 rate limits, and it bounds `capacity_posts` today |
| 12 | Extra categories to ban? | Edit the YAML; bump `policy_version`. No code. |

**Q2 and Q4 still matter most.** They decide whether Discovery and Distribution
are automatic or assisted, which remains the largest open variable.

**Q5 is the cheapest unblock and the one that limits the demo.** Scoring needs
no provider, but *reaching* `SCORING` needs `parse_campaign` and
`ethical_review_campaign`, which need an `LLMClient` adapter that does not exist
(`configure_providers` is never called anywhere in `src/` today). Until it
lands, a campaign has to be walked to `SCORING` by the integration suite's
fake-LLM path rather than by a real ingest. Write one adapter in
`infrastructure/providers/`, wire it through `campaign_tasks.configure_providers`
at start-up, and add it to the parameter list in
`tests/contract/test_port_contracts.py`. No gate changes.

---

## Environment notes

- Local venv at `.venv` (Python 3.11.4), project installed editable.
- Docker 28.5.1 / Compose v2.40 available.
- FFmpeg is **not** on the host — it lives in the container image only.
- Both policy YAMLs ship via `[tool.setuptools.package-data]`
  (`cros = ["core/policies/*.yaml"]`, a glob, so the economic policy needed no
  packaging change). A wheel built without them starts and then fails on the
  first review or the first score.
- No git repository yet. `git init` before M5 if you want history.
