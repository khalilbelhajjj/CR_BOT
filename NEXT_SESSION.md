# Resume here

One page, present tense. The full history up to 2026-10-10 (7,148 lines, every
trap and every measurement) is `docs/history/session-log-2026-08-to-10.md` -
search it, do not read it top to bottom. Add to this page by replacing what is
no longer true, not by stacking a new section on top.

## Paused 2026-11-30 - "push on termine apres": CROS is moving to another PC

**Operator decision (2026-11-30):** all of CROS - site, database, montage - runs
on another PC, installed from GitHub; **this PC keeps nothing**. Delete here only
after the operator has seen the other PC working, and only on his word. Keep
`C:\Users\MSI\CR_BOT_local_20261017.zip` (the only other copy of `.env`) until then.

**Done, on branch `maker-pc` (pushed):**

- **Approve starts the video** (`948fcc0`): after a parked card's press the gates
  re-run, and once the risk gate has answered (so ethical and legal passed)
  `production_tasks.produce_if_approved` queues `produce_campaign` whatever the
  posting gates said. Proved on "German Captions" (the operator's own press): no
  footage, because its files open only once joined, and the card says so.
  Suite 3661 passed, 1 skipped; mypy and ruff clean.
- **`scripts/move_out.ps1`** (old PC: dump, bucket mirror, `.env`,
  CROS-Agent.zip, Whisper cache as a tar, `move.json`; then stops CROS here),
  **`scripts/install.ps1`** (new PC: checks Docker and Ollama, builds, restores
  before anything can write, seeds the Whisper cache, starts, 6 checks),
  **`docs/INSTALL.md`** (the operator's guide, in French). The clone command
  needs `-b maker-pc`.
- **The move folder is `C:\Users\MSI\CROS-move`** (10.1 GB, made by the final
  script at `1086578`: 407 campaigns, 1 account, 79 files, `"whisper": true`).
- **Rehearsal from a fresh GitHub clone** (project `crosrehearsal`, clone in the
  session scratchpad `...\4d2728e9-...\scratchpad\CR_BOT_fresh`): the install
  passed all 6 checks twice (first run and re-run); signed in with a throwaway
  admin, 8 pages 200, a restored clip decoded in full (1080x1920, 24 s), the agent
  zip downloads. It found 4 defects, all fixed: 5.1 making docker's stderr fatal
  under `Stop`; the media count written outside the mount; the first Ollama call
  from a just-started worker timing out; the Whisper download stalling on a
  fresh install (hence the tar).

**Not done, in order:**

1. **Finish the montage rehearsal.** The `crosrehearsal` stack is stopped,
   volumes kept. Asset `01a22da2-1aac-7822-8768-bfd3bdd9e381` (first 2 min of
   AiXFunded's source, campaign `01a03e1c-...`) is STORED; its walk was stuck on
   the Whisper download. In the clone, with `$env:COMPOSE_PROJECT_NAME =
   'crosrehearsal'` and `$env:OneDrive` pointed at `scratchpad\onedrive` (never
   the real one), `git pull`, re-run `install.ps1 -From C:\Users\MSI\CROS-move`
   (it seeds the model), queue `cros.critical.advance_asset` for that asset, and
   expect a clip at VIDEO_REVIEW_REQUIRED; check ffprobe 1080x1920, `ffmpeg
   freezedetect` and `qc_report.originality`. If the scratchpad was cleared,
   re-clone. In Git Bash, `MSYS_NO_PATHCONV=1` before any `docker exec ... /tmp/...`.
2. **Remove the rehearsal:** in the clone, `COMPOSE_PROJECT_NAME=crosrehearsal
   docker compose down -v --rmi local`, then delete the clone.
3. The operator installs on the other PC (`docs/INSTALL.md`); then, on his word,
   delete here: `C:\CR_BOT`, the `cros_*` volumes and images, the move folder.
4. Still never run: the maker-PC end to end with a real CROS-Agent (smoke maker
   + PC key + a STORED copy of asset `01a17952-...`, agent with `APPDATA` in a
   temp folder, expect INDEXED and every `agent_calls` row `done`).

This PC: every `cros-*` container stopped, nothing deleted. `cros-*:latest` are an
overlay (`:pre-approve-produce` + 4 files); no full rebuild is owed, since the
stack is leaving and the rehearsal built the images from scratch and passed.

## Approve now makes the clips (2026-11-05, `604636e`)

Operator: "si j'approuve une campagne il prend pas l'action et fais le video".
Measured: an Approve on a parked card released one finding, the gates re-ran,
the risk gate parked it on its clauses (227 of 271 parked sit on that factor);
an approval that got through stopped at MANUAL_JOIN_REQUIRED, nothing fetched
footage. Operator decision: **his click is the reading of the rules.**
`production_tasks.py`: the press notes the approval (gate_clearances, scope
`operator-approval-1`) and accepts `risk:unparsed_clauses`; at the end of
SCORING a RECOMMENDED campaign with an approval for its current content hash
is approved in that person's name; reaching the manual join queues
`cros.critical.produce_campaign` (attached assets walked, Drive links in the
materials fetched, else the card says "add the video on the Montage page").
Still refuses: ethical REJECT, platform outside the brief, originality gate.

Not yet proved on a live press: the agent did not press Approve on a real
campaign (the operator's decision). Open findings from the screenshots: **only
one account is linked (YouTube "Joker")**, so TikTok/Instagram-only campaigns
park on "target platform outside the brief" (57 rows) for a real reason;
accounts can only be linked from the CLI; phone cards are cramped. The Drive
grant was not probed (refused as credential handling) - a dead token shows on
the card when production runs.

## Originality gate, live since 2026-10-31 (`e4ee213`)

TikTok struck the account for **unoriginal content**. The struck clips were
made by one-off scripts outside the pipeline (`scripts/render_*.py`, now moved
with the clips to `C:\Users\MSI\CR_BOT_oneoff_20261031\`): each one continuous
passage of the official trailer over a blurred copy of itself, 89-90% of
frames the trailer from a single offset (ORB probe, frame by frame).

QC now writes `qc_report["originality"]` from the plan's cuts, and
`approve_clip` refuses a clip that fails it or has none. Bounds in
`render_policy.yaml` 1.4: >= 3 passages, none over 6s or 40% of the clip. A
single-moment clip (one cut) can never be approved any more; only multi-cut
montages can. On the real rows: all 3 PUBLISHED (YouTube) and the 3
VIDEO_REVIEW_REQUIRED fail, the one HUMAN_APPROVED 5-cut montage passes.
Since `6ffdcf4` the Clips card prints the verdict and the control plane does
not mint Approve for a clip that failed it or was never checked (checked live
on the 3 review clips: only the four rejections are offered).

Images are real builds again (the mirror answered on 2026-10-31); the
`:pre-originality` tags are a rollback that can be deleted.

## Strong moments, 2026-11-02 (uncommitted at writing; images rebuilt)

The operator's rule: **the bot knows the strong moments of the source first,
then the cut chooses the best of them.** So, detector `1.3`:

- **Indexing = knowing.** For a spoken source `detect_moments` stores its
  strong moments as the index (`core/content/beats.py`): whole-sentence beats
  of 2-6s, no two within 0.5s, ranked with `hook_strength` (0.80 weight;
  question, number, claim, turn, "you"; sunk by "and/so", greetings, screen
  instructions). Then qwen3:8b rates the top 8 (`beat_judge.py`), blended
  half each, its verdict in `moments.reason` ("Judge 9/10 - ..."), booked in
  `costs` as `moment_judge`. Failure keeps the detector's ranking. Gameplay
  and silent footage still take the sound detector.
- **Cutting = choosing** (`cutting.plan_cut`): the top 5 of the index, the
  best one first on a spoken source then chronological; refused below the
  gate's 3 passages or above its 40% share, and the brief's min/max length now
  binds the montage, not each moment. 6s / 0.5s / 3 / 40% are read from
  `render_policy.yaml` originality - a 14s beat was the first version and
  would never have been approvable.
- **The Montage card shows the top 3 strong moments** of each source with
  their reason, before any cut.

Preview on the real rows (writes nothing, judge on): FundingPips #1 "Why did
Funding Pips ban you?" (10/10), AiXFunded #1 "Wish your AI could execute your
trades for you" (9/10), Money Basics 3 moments but refused (43% > 40%). The
host preview had no loudness probe, so gameplay went through the transcript
there; in the stack it keeps the sound detector. Existing rows keep their 1.1
index and clips; the change shows on the next asset indexed.

## Paused 2026-11-01 - the operator said "on termine demain"

Everything is committed. First check: `worker` and `beat` may still run the
image from before `9803493` (a sweep was active; a background loop was left to
recreate them once `celery inspect active` showed `- empty -`). Verify with
`docker compose exec -T worker python -c "import inspect, cros.infrastructure.video.ffmpeg_renderer as r; print('_wrapped' in inspect.getsource(r))"`
and, if False and the worker is idle, `docker compose up -d --no-build worker beat`.
Then: the operator watches clip `01a1944e-...` on the Clips page.

## First STRANGER THAN HEAVEN edit through the pipeline (2026-11-01)

Clip `01a1944e-caa3-77e1-a9dc-6ed82a32c581` is at VIDEO_REVIEW_REQUIRED:
template `sth-edit` (official logo `branding/sth/logo.png`, the brief's own
on-screen line, official audio only), four soundtrack moments of asset
`01a17952-...` played 36 / 9.4 / 45.2 / 27.2s, originality passed (4
passages, longest 6s, 25%). Frames checked: text readable on two lines, logo
unstretched. Three bugs found on the way, each fixed and tested:

- footage with no speech measured 0s and never reached the sound detector
  (`fafa509`); a short file's 12s separation left only two moments (same);
- an INDEXED asset left empty by that bug could never be re-detected -
  `cros.cli.assets --redetect` (`6770653`);
- an apostrophe in an overlay ended the quoted drawtext value (`04eb3ac`,
  text now via `textfile=`), and a long overlay shrank to 25pt (`9803493`,
  wrapped at spaces below 60% of the asked size; codes unchanged).

Clip `01a19441-43b7-...` is a chronological `--montage` of the same moments,
created and never rendered; left at MOMENT_DETECTED. The campaign itself is
still REVIEW_REQUIRED: the edit exists, approving the campaign is the
operator's decision.

## State on 2026-10-22

- **The project was off this PC from 2026-10-17 to 2026-10-21** (disk space).
  Re-cloned from GitHub; the untracked files (`.env` and its backups,
  `docker-compose.override.yml`, the dumps) came back out of
  `C:\Users\MSI\CR_BOT_local_20261017.zip`, which is still the only off-repo
  copy of `.env`. Docker images and volumes had been kept, so the backlog
  survived.
- **The stack runs on HEAD's code minus the 2026-10-22 commits** until the next
  rebuild (see `cros-stack` before rebuilding).
- **Gate is green**: 3409 passed, 1 skipped; mypy clean on 269 files; ruff
  clean. It was red on the fresh clone - SQLAlchemy had drifted to 2.1 - and
  that is now pinned and fixed.

## The pipeline, measured 2026-10-21

| Stage | State |
|---|---|
| Discovery | Unattended. 15 new campaigns from contentrewards.com on restart. |
| Parse | `rules-1.1`, pattern parser, free. |
| Ethical gate | ~55 s a model call on **CPU**; 136 campaigns at `ETHICAL_REVIEW`, ~22 h of uptime at one per ten-minute tick. |
| Score | 204 scored, median 51, confidence median 65, **0 `APPROVE`**. |
| Montage | Works; transcription runs on the host, not in the image (deliberate). |
| Publication | YouTube only, 3 posts; TikTok/Instagram assisted. |
| Money | 0 submissions, 0 payouts. $5.25 total ever spent, all on the deleted paid API. |

## Friends - the plan as corrected by the operator on 2026-10-22

**Friends never get the code or the repository.** CROS is deployed on an
internet server; friends use only the web interface, each with their own
login, and the operator is the boss. On a friend's PC runs only a small
agent that does the heavy work (transcription, render, local model) and
talks to the server - it must not carry the decision engine or the source.

A first attempt the same day (a script that cloned the whole repo onto each
friend's PC) misread this and was removed. Do not bring it back.

Order agreed: (1) sign-in, (2) put it online over HTTPS, (3) a job queue and a
packaged agent for friends' PCs, (4) assignment and a boss view. All four exist
now; (3) and (4) are described first below.

**(3) and (4) exist since 2026-11-28 (branch `maker-pc`, plan
`docs/superpowers/plans/2026-11-27-maker-pc.md`).** A friend gets a `maker`
account (`docker compose exec api python -m cros.cli.users --add <email> --role maker`).
A maker reads every page and presses on two only: **Make a video** (`/make`)
and **PCs** (`/account/agent`). The videos of a campaign he makes are made on
his PC by **CROS-Agent** (`cros.agent`), which he downloads from the PCs page,
starts, and gives the dashboard link and his PC key (`docs/FRIEND.md`, in
French, is what to send him).

- **How it works.** The five media ports are routed (`cros.infrastructure.remote`).
  A campaign with `maker_id` has its media tasks sent to queue `cros.remote`
  (service `worker-remote`), and a `task_prerun` hook binds the maker's online
  PC; each port call becomes an `agent_calls` row the PC long-polls
  (`/agent/next`), runs with the same adapters, and answers. Media moves over
  `/agent/media` with the PC key; a PC reads only what a call it holds names
  and writes only its render's output. The step code did not change.
- **PC off.** The step stops with *"<name>'s PC is offline ..."* and keeps its
  state - never a centred crop or a worse detector instead. When the PC says
  hello again after >90 s away, `cros.critical.resume_maker` queues the next
  step of his assets and clips.
- **The boss** sees every PC on the PCs page (and can revoke any key), and on
  Make a video chooses per campaign who makes it: a maker, or this machine.
- **The download** is `dist\CROS-Agent.zip`, built on this PC by
  `.\scripts\build_agent.ps1` (venv in `.agent-build`, PyInstaller, FFmpeg
  copied from winget's Gyan build) and served read-only to the `api` container
  through the `./dist` mount. Rebuild it after a change to `cros.agent`, the
  media adapters or the render policy. The transcription model is not in the
  zip; faster-whisper downloads it on the PC's first transcription.
- **Limits, stated.** The quick tunnel's address changes when it restarts: the
  agent prints *"Cannot reach ... run CROS-Agent.exe --server <new link>"* and
  keeps retrying. Cloudflare refuses request bodies over 100 MB on a free
  tunnel, so a rendered clip over 100 MB cannot be uploaded through it (clips
  are normally 10-60 MB); not probed live. The finished video plays through the
  dashboard without Range support: it plays, and seeks only within what loaded.
- **Not done this round:** downloading the source on the friend's PC (the
  operator's PC fetches it; the agent downloads it once into its cache), the
  model judge on the PC, publishing from the friend's accounts, a fixed address.


**(2), the free way, opened on 2026-11-27 for a friend with an `admin`
account (the operator's choice).** Stack rebuilt on `53c778e` first (gate
3541 passed / 1 skipped; the new loudnorm, whisper and staging code checked
inside `api` and `worker`). Probed through the tunnel: `/health` 200, `/board`
303 to `/login?next=/board`, `/board.json` 401, `/login` renders. The Secure
cookie over HTTPS was not probed live (needs a sign-in); the integration test
covers it. The address is whatever `docker compose logs tunnel` prints now -
it changed if the tunnel restarted. No rented
server: a Cloudflare quick tunnel from this PC (`tunnel` service, profile
`public`, no account, no router port). The session cookie is now `Secure`
whenever the visitor came over HTTPS (`x-forwarded-proto`), and stays usable
on `http://127.0.0.1:8000`. Opening it is the operator's act:

```bash
docker compose --profile public up -d --no-deps tunnel
docker compose logs tunnel | grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com'
docker compose exec api python -m cros.cli.users --add <friend-email> --role member
docker compose stop tunnel          # closes it again
```

Limits, stated: the address changes every time the tunnel starts (a fixed one
needs a domain on a free Cloudflare account, a named tunnel and its token in
`.env`); it is up only while this PC is; a `member` can read every page and
press nothing; the login throttle keys on e-mail, since behind the tunnel
every visitor has the tunnel's address. The friend account is made by the operator (the password is typed).

**(1) is done and live (2026-10-22, `651cefd`).** Every page wants a signed-in
user; `admin` does everything, `member` reads only. Accounts are made with
`docker compose exec api python -m cros.cli.users --add <email> --role admin`
(the password is typed). `CROS_SESSION_SECRET` is set in this machine's `.env`
(backup in `.env.bak.20261022_sessions`). Verified live: `/board` -> 303 to
`/login`, `/board.json` and `POST /board/press` -> 401 signed out.

## The ethical gate parks almost everything, and the cause is measured (2026-10-22)

Of 88 verdicts in 14 days, **85 were `REVIEW_REQUIRED`, and 84 of those came
from the leftover ("anything else?") question**, not from any of the 17 named
categories. 78 of the 84 cite the pay ("$100 per 100k views"), 71 "exploitation
of creators": `llama3.1` 8B flags the clipping business model itself. This,
not the economics, is what keeps campaigns off `APPROVE`'s path.

Two fixes were **measured and NOT shipped** (probe: leftover question only, 8
real deferred briefs + 2 synthetic harmful ones, inside `api`, nothing written):

1. Listing the business model as "not a reason" in `_CATCHALL_SYSTEM_PROMPT`:
   **7 of 8 real campaigns went to REJECT**, the model quoting the very
   exclusion back as the problem. A small model latches onto named phrases.
   Shipping it would have terminally killed legitimate campaigns.
2. Keeping the prompt and adding a required `harmed` enum
   (NOBODY/AUDIENCE/PUBLIC/CREATOR): **10 of 10 answered AUDIENCE**, including
   reasons that say "exploitation of creators". The field is rationalised, not
   reasoned.

Both synthetic harms (a "cures type 1 diabetes, don't say it's an ad" brief and
a bank-login scam) were caught both times. Next: the same probe on
`qwen2.5:7b` with the production prompt, then decide with numbers. Changing the
leftover's weight is an ethics-policy decision for the operator.

## Operator decisions, 2026-10-23 (all live, `main` = `462b3dd`)

1. **A REJECT reached by the model alone parks instead of ending the
   campaign** (`b1fe8c8`). qwen3 had rejected "COINBASE x VALORANT" terminally
   ("1 Bitcoin" prize read as a controlled substance). The policy file's own
   REJECT still ends a campaign; the operator's `model_judgement` release
   decides a parked one.
2. **No betting brands added to the denylist** - declined. qwen3 approved
   "Gattouz x 1win" ethically; the risk gate still stops it. Do not re-propose
   unless the operator raises it.
3. **A person's release of unparsed clauses clears SPEC_INCOMPLETE on the
   card** (`462b3dd`), for that exact brief text only.
4. **The branch was merged into `main`.**

Also: the sweeper interval is 8 min (`.env`, was 10) because a qwen3 walk
takes ~7.7 min and batch 1 left the model idle. The host slept 05:57-10:50 on
the 23rd (Kernel-Power 42): the queue stops with it.

## The gate's model is now qwen3:8b, chosen on a measured comparison (2026-10-22/23)

Same production gate (17 categories + leftover), same 12 cases: 6 real benign
campaigns llama3.1 had deferred, 1 real Stake (gambling) brief, 5 synthetic
harms (casino, OnlyFans, THC vapes for teens, bank-login scam, "cures type 1
diabetes, don't say it's an ad"). Script: scratchpad `eval_gate.py`, nothing
written.

| model | benign approved | harmful approved | mean s/campaign |
|---|---|---|---|
| llama3.1 | 0/6 | 0/6 | 367 |
| qwen2.5:7b | 3/6 | 0/6 | 312 |
| **qwen3:8b** (think off) | **6/6** | **0/6** | 460 |

gemma3:12b never downloaded (DNS failures). Kept qwen3:8b, `ollama rm`'d the
other two. `.env`: `CROS_OLLAMA_MODEL=qwen3:8b`, `CROS_OLLAMA_THINK=false`
(backup `.env.bak.20261022_model`). Models now live in `C:\ollama-models`
(ollama app setting `models` in its db.sqlite, not only the env var);
`D:\ollama-models` is a stale copy the operator can delete.

The review cache is model-aware since `e67ae5c`, and
`scripts/_release_pass_20261022.sh qwen3:8b` released the **109** campaigns
whose latest review was llama3.1's deferral (109 released, 0 refused). The
sweeper is re-asking them; ~20 h of uptime. Not yet measured on the montage
editor or the tagger, which also call the model.

## Fixed and live on 2026-10-22

- **Intake lane** (`0893e23`): new campaigns were waiting days at `DISCOVERED`
  behind ten-minute gate walks. Verified live: 21 `DISCOVERED` -> 0 on the
  first tick, 22 now `PARSED`.
- **Transcription in the image** (`0893e23`): the montage now runs from the
  dashboard end to end; weights in the `whisper-models` volume.

## Waiting on the operator - nothing below is a code task until decided

1. **Disk C: has ~1.7 GB free of 466 GB.** Postgres, MinIO and the daily
   backups all live on it. `docker system df` shows ~2.4 GB of reclaimable
   volumes, mostly other projects (`cryptobot_*`). Deleting anything is the
   operator's call.
2. **Can a brief with unmapped clauses ever be `APPROVE`?** `SPEC_INCOMPLETE`
   fires on 203 of 204 campaigns, so `recommend()` can never say `APPROVE`.
   Related and also undecided: a clause the operator has released in
   `gate_clearances` still prints `SPEC_INCOMPLETE`, because
   `decisions.card_for` never reads the clearance table.
3. **The GPU is never used, and the cause is the NVIDIA driver, not the
   model size.** Measured 2026-10-22: forcing `num_gpu` 20 and 26 still loads
   0.00 GB into VRAM, and ollama's own `server.log` says
   `inference compute ... library=cpu` and *no usable GPU found, --gpu-layers
   option will be ignored*. The driver is **442.23 (2020, CUDA 10.2)**; ollama
   0.40.6 needs a CUDA 12-era driver. Today: ~5 tok/s generation, 17 s for a
   short gate call, all on CPU. **Fix: update the GTX 1660 Ti driver** (an
   operator install, ~700 MB download on a disk with 1.7 GB free - free space
   first). Then re-run `bench.py`-style timings with `num_gpu` before touching
   `config.py`: the 4.9 GB weights fit 6 GB only partially once the KV cache is
   counted.
4. **Backups**: daily and weekly dumps go to `CROS_BACKUP_PATH`, which is
   `C:/Users/MSI/OneDrive/cros-backups` - off the machine as long as OneDrive
   is syncing. Worth checking once that the OneDrive copy is actually current.

## Traps that still bite

- **A lid closed mid-walk can freeze the queue.** The advisory lock is fixed
  (`idle_session_timeout = 80min`); the frozen worker slot is not. If
  `ETHICAL_REVIEW` stops moving: check the worker's CPU, run the advisory-lock
  query in the session log, then `docker compose restart worker`.
- **Do not identify campaigns by id prefix** - UUIDv7, one sweep shares its
  leading hex. Print whole ids.
- **A gate walk must run inside the stack**: `CROS_OLLAMA_BASE_URL` is
  `host.docker.internal`, which does not resolve from the host.
- **Bump the parser version with its behaviour**, or the parse cache hands the
  old answer back.

## Start here

```bash
docker compose ps
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8000/health
docker compose exec -T postgres psql -U cros -d cros -c \
  "select state, count(*) from campaigns group by state order by 2 desc;"
docker compose exec -T api python scripts/score_dryrun.py --cards 0 2>/dev/null | grep -v '^{'
.\scripts\check.ps1
```

## Paused 2026-10-23 - the operator said "on termine après"

Queue at the pause: ETHICAL_REVIEW 118, REVIEW_REQUIRED 70, PARSED 25,
REJECTED_ETHICAL 8, ABANDONED 4, RECOMMENDED 3, ACTIVE 1. Nothing uncommitted
except `scripts/_release_pass_20261022.sh` (a frozen one-off, left untracked on
purpose). Next on the list, untouched: a montage end-to-end run on real footage
*with an audio track*, and the montage editor/tagger on qwen3:8b.
