# Resume here

**M0, M1, M2, M3 and M5 are complete and verified**, and transcription is no
longer a stub — open question 9 is answered and the faster-whisper adapter is
wired. Nothing is half-finished. 935 tests pass with no infrastructure,
**1049 with PostgreSQL and zero skips**, `ruff` and `mypy` are clean on 116
source files, and branch coverage on `cros.core` is 97.7% against a 90% gate —
with `cros.core.content` at 100%.

**M4 (templates, content types A–E, FFmpeg, AI UGC, QC) is next.** M3 leaves it a
queue of spans to cut and a `clips` table nobody has written to yet.

## Restart in 4 commands

```powershell
cd C:\CR_BOT
copy .env.example .env          # set POSTGRES_PASSWORD and MINIO_ROOT_PASSWORD
docker compose up -d
curl http://127.0.0.1:8000/ready
```

Verifying the suite needs two things a fresh clone does not have:

1. **`docker-compose.override.yml`** — the committed stack publishes no database
   port, and the suite runs from the host venv. It is gitignored, so it does not
   survive a clone; recreate it:

   ```yaml
   services:
     postgres:
       ports:
         - "127.0.0.1:5432:5432"
     minio:                      # for cli.assets, which stores media and
       ports:                    # now reads it back to transcribe it
         - "127.0.0.1:9000:9000"
   ```

2. **Migrations.** Conftest expects the schema to exist and does not create it
   (SPEC 12 — never `create_all`). Against a fresh volume:

   ```powershell
   $env:CROS_DATABASE_URL="postgresql+psycopg://cros:<pw>@localhost:5432/cros"
   .venv\Scripts\python.exe -m alembic upgrade head
   ```

Then:

```powershell
.venv\Scripts\python.exe -m pytest                # 935 passing, 114 skipped

$env:CROS_TEST_DATABASE_URL="postgresql+psycopg://cros:<pw>@localhost:5432/cros"
.venv\Scripts\python.exe -m pytest                # 1049 passing, 0 skipped (~4.5 min)
.venv\Scripts\python.exe -m ruff check src tests migrations
.venv\Scripts\python.exe -m mypy src
```

The operator's way in:

```powershell
.venv\Scripts\python.exe -m cros.cli.control --check   # token + allowlist, then exit
.venv\Scripts\python.exe -m cros.cli.control           # poll loop
.venv\Scripts\python.exe -m cros.cli.score --all --dry-run
.venv\Scripts\python.exe -m cros.cli.assets --list
```

---

## What M3 built

*(Committed as `c23257d`. The transcription adapter that followed it is
described under "Q9, answered" below.)*

```
REGISTERED ──ingest──→ DOWNLOADING ──→ STORED ──transcribe──→ TRANSCRIBED ──detect──→ INDEXED
```

| Component | Where |
|---|---|
| The moment detector, pure | `core/content/moments.py`, `core/content/models.py` |
| Its numbers, versioned and digested | `core/policies/content_policy.yaml`, `content_loader.py` |
| The download port, and the ceilings on it | `core/ports/media_fetch.py` |
| HTTPS fetch pinned to the validated address | `infrastructure/media/http_fetcher.py` |
| Assets, transcripts, moments | `infrastructure/postgres/{assets,transcripts,moments}.py` |
| The three steps, guarded and audited | `infrastructure/workers/asset_tasks.py` |
| Walking an asset as far as it can go | `pipeline.advance_asset` |
| The operator's way in | `cli/assets.py` |

**No migration was needed.** `assets`, `transcripts` and `moments` all shipped in
the initial schema `086228c1a042`, and `compare_metadata` still reports zero
drift. One ORM annotation changed — `Transcript.segments` is now
`Mapped[list[dict]]`, which is what the column always held.

### The invariants M3 added

1. **A moment's score is a ranking key, never a prediction.** It orders one
   asset's candidates against each other. Every line that prints one says so,
   the same way every break-even figure says it is a threshold.
2. **An absent signal is absent, not zero.** The divisor is the weights of the
   signals actually available, so a transcriber that reports no confidence is
   not penalised for a field it never claimed to fill. Availability is fixed for
   a whole run, which is what keeps scores comparable inside one.
3. **A score is recomputable from its own explanation.** Each signal carries its
   value and its weight, both quantised, so `Σ(value × weight) / Σweight` equals
   the score in the payload. A unit test asserts it on every moment.
4. **A checksum is the identity of an asset.** Computed while the bytes stream
   in, checked before anything is stored, so the same video from a second link
   costs no put and no second transcription.
5. **Moments are never overwritten.** A published clip names one. Re-detecting
   means bumping `detector_version`; the store refuses a second run at the same
   version even if the state machine somehow allowed it.
6. **The socket goes to the address that was validated.** Name resolved once,
   `Host` and TLS SNI still carrying the hostname. Redirects are revalidated
   here rather than delegated to httpx — a client that follows redirects on its
   own has undone every check its caller made.
7. **Finding nothing is an answer.** An asset whose speech never fills the clip
   window reaches `INDEXED` with an empty index and factors saying why. `FAILED`
   would claim the media is broken when the detector simply found nothing.

### Decisions taken during M3, worth not relitigating

- **Six signals, and no seventh.** Everything the detector uses is derivable
  from the transcript and the brief, and checkable by hand afterwards. There is
  no signal for excitement, emotion or virality: those cannot be computed from a
  transcript without inventing them, and an invented signal with a plausible
  name is the most expensive kind of fabricated number, because it looks like
  evidence.
- **Candidates start only at an anchor** — the start of the media, a pause, or
  the segment after a completed sentence. A quality rule first (a clip starting
  mid-word is the most visible defect a clipper can ship) and a complexity bound
  second. A transcript with neither punctuation nor pauses falls back to every
  segment start and discloses that it did.
- **Times are `Decimal` throughout the domain.** The transcriber's floats are
  converted once, at the boundary, so the score, the audit payload and
  eventually the FFmpeg seek all read the same exact value. `float` appears only
  at the `moments` columns, which are `double precision`; the event keeps the
  exact strings.
- **A brief's clip window is intersected with the hard bounds, never clamped
  into them.** A brief asking for 3-second clips is refused with a reason rather
  than served 15-second ones it never asked for.
- **`DOWNLOADING` carries no step in the walk.** An asset found there is one
  whose ingestion crashed between its two transitions, and re-driving it would
  fetch again on top of a partial upload. It stops for a human.
- **Local files bypass the fetcher entirely.** There is no request to guard: the
  operator named a path on the machine CROS runs on. The extension decides the
  media type and an unknown one is refused, because a mislabelled asset fails in
  FFmpeg in M4 where the cause is far less obvious.
- **`Walk.campaign_id` became `Walk.entity_id`.** One walk now drives two
  machines, and a field named after one of its two callers lies half the time.

---

## Known gaps, in the order they will bite

1. **`cleared_types` is still not persisted** (open since M1). The LegalGate
   computes exactly which production types rights have cleared and it survives
   only in the `LEGAL_REVIEWED` event payload. So `score_campaign` prices over
   the types the *brief* permits, a superset, and `pipeline._brief_types` feeds
   the risk gate the same superset. It errs safe — assessing more types can only
   raise a risk level — but a type the brief allows and rights do not cover can
   still win `best_of`. Fix: a `cleared_content_types` JSONB column on
   `campaign_rules`, read in `_score_context` and in `_brief_types`. **This is
   the smallest well-specified job left and it is now the oldest.**
2. **Nothing sweeps on a schedule.** `advance` and `advance_asset` walk one
   entity because a human asked; no timer calls either. Deliberate for now — a
   sweeper that retries a gate that just refused is a way to spend money on the
   same refusal repeatedly — but it is the obvious next orchestration piece.
3. ~~**An asset's duration comes from its transcript**~~ — **closed for real
   media.** faster-whisper reports the decoder's own `info.duration`, which is
   the container's, and the adapter passes that through rather than the end of
   the last segment. A transcript produced by a provider that reports no
   duration would still fall back to the old behaviour, and `record_duration`
   still does not overwrite a value already there.
4. **`observation_count` is always 0** until M6/M7 record real posts, so every
   score reports EV as `UNKNOWN`. The EV code path is built and tested anyway.
5. **The recipe quantities and the signal weights are stated, not measured.**
   Both shift every result in the same direction, invisibly. `costs.amount_estimated`
   vs `amount_actual` corrects the first (V7 #7); M7's measurement of published
   clips corrects the second. M3 now produces real `costs` rows for
   transcription — at zero, which is honest for a local model, and the
   `audio_seconds` unit is what a hosted API's bill would be checked against.
6. **`PayoutModel.TIERED` is unmodellable.** `PayoutTerms` has one rate and no
   tier table, so a ladder is refused rather than mispriced as flat.
7. **AI UGC still does not fit the `$0.50` per-clip ceiling** (TYPE E costs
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
| 9 | Local or rented GPU? *(GTX 1660 Ti, 6 GB)* | **Answered — local.** `medium` in int8, adapter shipped; see below |
| 10 | Maximum daily infrastructure budget? | Answered — `5.00` |
| 11 | Maximum posts per account per day? | M6 rate limits; bounds `capacity_posts` today |
| 12 | Extra categories to ban? | Edit the YAML; bump `policy_version`. No code. |

### Q9, answered: `infrastructure/providers/whisper.py`

`WhisperTranscriber` implements `TranscriptionClient` against local
faster-whisper, wired in `cli/assets.py` through
`configure_content(transcriber=...)`, and in the contract suite's parameter list
beside the fake — the same arrangement `HttpMediaFetcher` has, with the one
thing a unit test cannot have (there, the network; here, the decoder) stubbed
and everything else real.

- **Optional install**: `pip install 'cros[transcription]'`. Absent, an asset
  walks to `STORED` and stops there naming what to install.
- **`ProviderUnavailableError` does not fail an asset.** `transcribe_asset`
  re-raises it instead of transitioning to `FAILED`: a missing package, weights
  that will not load and a GPU refusing a compute type are not statements about
  the media. A decoder that choked on *this file* still fails the asset.
- **The model identity is configuration, not what loaded.**
  `faster-whisper/<model>@<compute_type>`, from `CROS_WHISPER_MODEL` and
  `CROS_WHISPER_COMPUTE_TYPE`. The device is deliberately absent: `auto` may
  pick a GPU today and a CPU tomorrow, which changes the speed and not the
  weights, and a cache key that flipped with it would pay for the same
  transcription twice.
- **Confidence is `exp(avg_logprob)`** — the geometric mean of the token
  probabilities the decoder reported, and nothing more. Where the field is
  missing the confidence is `None`, because the detector's divisor counts only
  the signals it actually has.
- **Pin `CROS_WHISPER_LANGUAGE`.** Auto-detect is a guess: on the first real run
  through this adapter, whisper labelled a minute of English narration `fr` at
  0.61. The words survived; the label did not, and the label is what a
  downstream language filter would believe. When it is pinned, the transcript
  reports *no* detection confidence — faster-whisper answers `1.0` there, which
  is true of what it did and false about the audio.

**It has been run against real audio, not only stubs.** A 63-second WAV, host
venv, `small` in int8 on CPU: model load 191 s cold (download included),
13 s to decode, 11 segments, 18 candidates, 2 moments — the best
`00:32.560–01:02.120` at 0.903, opening and closing on a sentence. The asset's
`duration_s` is 63.205, which is the container's, not the end of the last
sentence.
- **FFmpeg is no longer a blocker here.** faster-whisper decodes through PyAV,
  which ships the FFmpeg libraries in its wheel. There is still no `ffmpeg` on
  the host, and M4 needs one to cut and encode.

**Q5 is now the cheapest unblock left.** `LLMClient` through
`campaign_tasks.configure_providers`, the same shape of job. A campaign still
reaches `SCORING` only via the integration suite's fake LLM, so the control
plane has been exercised against seeded campaigns rather than one that arrived
on its own.

Q2 and Q4 remain the largest open variables overall.

---

## Environment notes

- Local venv at `.venv` (Python 3.11.4), project installed editable.
- Docker 28.5.1 / Compose v2.40. Docker Desktop must be running before
  `docker compose` does anything; launch
  `C:\Program Files\Docker\Docker\Docker Desktop.exe` and wait for
  `docker info` to succeed.
- FFmpeg is **not** on the host — container image only. No longer a problem for
  transcription (PyAV, which faster-whisper decodes through, ships the FFmpeg
  libraries inside its wheel), and still a live one for all of M4, which has to
  cut and encode.
- `docker-compose.override.yml` now also publishes **MinIO** on
  `127.0.0.1:9000`. `cli.assets` runs from the host venv, stores media and — now
  that transcription is wired — reads it back out, so without this it reaches
  the database and not the bucket. Running it from the host also needs
  `CROS_S3_ENDPOINT=http://localhost:9000` and a `CROS_DATABASE_URL` pointing at
  `localhost`, because `.env` names the container hostnames.
- All three policy YAMLs ship via `[tool.setuptools.package-data]`
  (`cros = ["core/policies/*.yaml"]`). A wheel built without them starts and then
  fails on the first review, the first score or the first detection.
- `.env` and `docker-compose.override.yml` are both gitignored and both are
  needed locally. Neither survives a clone.
- **Three things in `.env` were wrong and are now fixed**, all of them the same
  shape — a value that had drifted from the one the container was started with,
  so nothing said so until something tried to connect:
  - `CROS_DATABASE_URL` carried a password that was not `POSTGRES_PASSWORD`.
    Every container that talks to the database was failing on it, which is why
    `/ready` answered 503 while `docker compose ps` said healthy.
  - `CROS_S3_ACCESS_KEY` and `CROS_S3_SECRET_KEY` were **empty**, so every S3
    call was unsigned and MinIO answered 403. They are the `MINIO_ROOT_*` pair,
    as `.env.example` shows. Nothing had noticed because the test suite uses
    `InMemoryStorage` and never touches the bucket.
- The full integration run takes about 4.5 minutes; the no-infrastructure run
  takes under 3 seconds.
