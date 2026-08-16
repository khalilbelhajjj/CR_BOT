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

## Status: M2 (EconomicEngine) — complete

| Milestone | Scope | Status |
|---|---|---|
| **M0** | Repo, Docker, DB + migrations, state machines, audit log, ports + fakes, kill switch, security, backup/restore, tests | ✅ **done** |
| **M1** | Parser, RulesSpec, ethical policy, EthicalGate, LegalGate, RiskGate, eligibility, pipeline tasks | ✅ **done** |
| **M2** | EconomicEngine, cost model, break-even, saturation, capacity, ranking, scoring CLI | ✅ **done** |
| M5 | Telegram control plane *(moved ahead of M3/M4 — see below)* | ⬜ next |
| M3 | Assets, transcription, moments, indexing | ⬜ |
| M4 | Templates, content types A–E, FFmpeg, AI UGC, QC | ⬜ |
| M6 | Publisher adapters, assisted mode, idempotent publication | ⬜ |
| M7 | Metrics, submissions, payouts, reconciliation, disputes, quarantine | ⬜ |
| M8 | Prediction tracking, calibration, exploration, allocation optimisation | ⬜ |

**M5 runs before M3/M4** because Telegram is the only operator interface. M2's
output is readable today through `python -m cros.cli.score`, which is enough to
verify the engine and not enough to run the system on.

**M0–M2 contain zero real provider integrations.** Every external service sits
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

The ethical policy lives in `src/cros/core/policies/ethical_policy.yaml`. It is
the deterministic first layer of the gate and it ships with a default set of
categories — edit the file and bump `policy_version` to change what CROS
refuses; no code changes. Verdicts record a digest of the file they were reached
under, so a forgotten version bump is still detectable.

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

Put the result in `CROS_CREDENTIAL_ENCRYPTION_KEY`. M0 never uses it, but the
value must exist before M6 stores any platform token.

### 2. Start

```bash
docker compose up -d
```

Services: `postgres`, `redis`, `minio`, `minio-init`, `api`, `worker`, `beat`,
`backup`.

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

### 4. Score what is waiting

```bash
python -m cros.cli.score --all --dry-run     # price the backlog, write nothing
python -m cros.cli.score --all               # score and move every campaign
python -m cros.cli.score --campaign <uuid>   # just this one
```

The dry run is a genuine preview: the engine is pure, so the same inputs produce
the same score the real run would write. Use it to sanity-check the price table
against real campaigns before letting anything transition.

Nothing sweeps on a schedule yet — the CLI is what drives scoring until M5.

---

## Architecture

```
cros/
├── core/                    ← pure domain. No I/O, no SQLAlchemy, no vendors.
│   ├── domain/              ← states, transitions, events, RulesSpec
│   ├── economics/           ← cost, break-even, saturation, capacity, ranking
│   ├── policies/            ← ethical + economic policy YAML and their loaders
│   ├── ports/               ← the interfaces to the outside world
│   ├── services/            ← idempotency, kill-switch contract
│   ├── config.py            ← environment-only configuration
│   ├── redaction.py         ← secret scrubbing
│   └── logging.py           ← structured logs + correlation ids
│
├── campaign/discovery/      ← ManualIngestSource (the default path)
├── infrastructure/
│   ├── postgres/            ← models, migrations glue, audit, transitions,
│   │                          kill switch, idempotency store
│   ├── storage/             ← S3/MinIO adapter
│   ├── security/            ← SSRF guard, credential encryption
│   ├── workers/             ← Celery app, execution guards, tasks
│   └── fakes/               ← in-memory implementation of every port
├── cli/                     ← `python -m cros.cli.score`, the operator's way in
└── api/                     ← health, readiness, status
```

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

### The audit log cannot be edited

`events` is append-only, enforced by a PostgreSQL trigger — not by application
convention. `UPDATE`, `DELETE` and `TRUNCATE` are all refused by the database:

```
ERROR:  events is append-only; UPDATE is not permitted
```

An audit log that can be edited is not evidence, and the dispute files planned
for M7 are only worth anything if this holds.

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

### Idempotency keys are derived, never generated

A random key protects nothing, because a retry generates a different one. Keys
are derived from business identity — `sha256(clip + account + platform)` — so a
retry computes the same value, hits the unique constraint, and returns the
existing outcome. The database arbitrates, not the application.

### No fabricated numbers

Risk is ordinal (`LOW / MEDIUM / HIGH / BLOCKED`) plus contributing factors,
never a probability. Confidence is `NO_DATA / LOW / MEDIUM / HIGH` and always
reported with its observation count.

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

From M5 this is the `/kill` Telegram command.

### Backups

Automatic: the `backup` service dumps daily (weekly copy on Sundays), keeping
7 daily and 4 weekly, on a volume **separate from the database** — a backup
living on the volume it protects is not a backup.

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

Integration tests need a migrated PostgreSQL and are **skipped** without one:

```bash
export CROS_TEST_DATABASE_URL="postgresql+psycopg://cros:<pw>@localhost:5432/cros"
pytest -m integration
```

Current state: **691 tests without infrastructure, 757 with PostgreSQL, all
passing; 96.9% branch coverage on `cros.core`.**

| Marker | What it proves |
|---|---|
| `unit` | Domain logic. Transition tables are checked over the **full cartesian product**, not a sample — as is the ethical gate's deterministic × model verdict matrix. |
| `contract` | Every port, one suite. `LLMBriefParser` and `FakeBriefParser` are held to identical assertions. |
| `integration` | Append-only trigger, transitions, idempotency, kill-switch persistence, and the campaign pipeline end to end. |
| `security` | Redaction, SSRF, kill-switch guard, fail-closed behaviour. |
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
| `CROS_CREDENTIAL_ENCRYPTION_KEY` | Fernet key for stored OAuth tokens |
| `CROS_TELEGRAM_BOT_TOKEN` | Control plane (M5) |
| `CROS_TELEGRAM_ALLOWED_USER_IDS` | Comma-separated. **Empty = nobody authorised.** |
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

**Publishing a video** — every publication requires visual review.

```
QC_PENDING → VIDEO_REVIEW_REQUIRED → [APPROVE & PUBLISH] → PUBLISH_PENDING → PUBLISHED
```

Control-plane buttons carry only an opaque `action_id` pointing at a
`telegram_actions` row holding the expected state and an expiry. Consumption is
`UPDATE ... WHERE consumed_at IS NULL`; zero rows means already pressed. One
mechanism answers double-click, replay and stale scrollback.

---

## Licence

Proprietary. Personal use.
