# Putting CROS on a machine that is always on

The laptop is not always on, and everything CROS does by itself — polling for
briefs, measuring what posts got, telling you something broke — only happens
while it is. This moves the always-on half to a box that costs about four euros
a month, and leaves on the laptop the one thing that has to stay there.

`scripts/deploy.sh` does the machine. This does the three things a script
cannot: getting the box, re-issuing the secrets, and changing what the laptop
is still running afterwards.

---

## What runs where, and why the split is not a compromise

| | Where | Why |
|---|---|---|
| Postgres, Redis, MinIO | server | state, and it has to survive the laptop being shut |
| Brief polling, gates, scoring | server | this is the part that must not wait for you |
| Measurement, reconciliation | server | view counts are read on a schedule or not at all |
| Dashboard | server | reachable from the phone over Tailscale |
| Rendering (FFmpeg) | server | two ARM cores cut a 60-second vertical clip in well under a minute |
| **Transcription (Whisper)** | **laptop** | see below, and see §5 — it needs a route back in |

Transcription staying behind is not a limitation this deployment introduces —
**the container image has never shipped faster-whisper**, deliberately, because
it carries the CTranslate2 runtime and downloads model weights on first use.
`docker/Dockerfile` says so in a comment older than this file. An asset that
needs transcribing parks at `STORED`, and one command on the laptop finishes it:

```
python -m cros.cli.assets --advance <asset-id>
```

So the honest shape is: **everything decides, publishes and measures without
you; new footage waits for the laptop.** That is the opposite of today, where
nothing at all happens without it.

---

## 1. The box

**Hetzner Cloud CAX11.** 2 ARM vCPU (Ampere), 4 GB RAM, 40 GB disk, ~3.80
EUR/month, and it stays on.

**The sizing is measured, not guessed.** The whole stack idles at **1.0 GB of
RAM and 2.8 GB of disk**. An earlier version of this file specified 12 GB and
200 GB; those were never CROS's requirements, they were one provider's free
allowance written down as if they were.

Create it with:

* Location: **Falkenstein** (any is fine; this one is cheapest and nothing here
  is latency-sensitive)
* Image: **Ubuntu 22.04**, arm64
* Type: **CAX11** — on the Arm64 tab. The x86 tabs are a different price and a
  different image.
* SSH key: paste `~/.ssh/id_ed25519.pub`. Do not take a root password by email.
* **Firewall: none. Do not open any ingress port.** Not 8000, not 80, not 443.
  Tailscale needs none, and the dashboard has no password precisely because
  nothing off-box can reach it.

Then `ssh root@<ip>` — on Hetzner's Ubuntu image the default user is `root`,
not `ubuntu`.

### Why not the free tier

Oracle Cloud Always Free was the plan and it did not work: the sign-up jammed
after the 0.93 EUR card-verification hold. It also has two properties worth
recording so nobody proposes it again — it **halved the free allowance in June
2026** with no announcement, and it **stops an instance that stays under 5% CPU
for 24 hours**, which is exactly what CROS looks like between its ten-minute
wakeups. `docker-compose.prod.yml` used to carry a `keepalive` container solely
to burn a core and look busy for that policy. It is deleted. Hetzner reclaims
nothing.

Four euros a month is also not the real cost of running this. **The model calls
are**: roughly 7 USD/month once discovery runs 24/7, from CROS's own `costs`
table (~0.07 USD per campaign discovered, parsed and gated; ~0.08 USD per
model-planned clip). FFmpeg, Whisper and the YouTube API are all zero. The host
is the cheap half.

---

## 2. The secrets, before anything is copied over

Everything in the laptop's `.env` lives in plaintext there, and one of them is
known to have been written to logs. Moving the file as-is would put those same
secrets on a public host. Re-issue each one — it is also the moment the Drive
grant has to be redone anyway, because Google is already refusing it.

| Secret | Where | Note |
|---|---|---|
| ~~`CROS_TELEGRAM_BOT_TOKEN`~~ | BotFather → `/revoke` | **Gone 2026-09-29.** Not a secret to move, a secret to revoke: `httpx` logged it at INFO before that was fixed, and nothing here revokes it for you |
| `CROS_IMAP_PASSWORD` | Google account → App passwords | revoke the old one after |
| `CROS_DRIVE_REFRESH_TOKEN` | `python -m cros.cli.drive --authorize` | already dead — Google answers 400. Take the `drive.file` scope at the same time if you want CROS writing to Drive |
| `CROS_YOUTUBE_REFRESH_TOKEN` | `python -m cros.cli.youtube --authorize` | same OAuth client as Drive; one consent covers both, and the client is not per-host — copy it |
| ~~`CROS_ANTHROPIC_API_KEY`~~ | console.anthropic.com | **Gone 2026-10-05** with the paid provider. Revoke the key there: it was once pasted into a chat |
| `CROS_CREDENTIAL_ENCRYPTION_KEY` | `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` | new key for the new host |
| `POSTGRES_PASSWORD`, `MINIO_ROOT_PASSWORD` | generate | never reuse the laptop's |

The Google consents open a browser and cannot be completed unattended. Run
those two on the laptop, then copy the resulting refresh tokens into the
server's `.env`.

---

## 3. The machine

```sh
ssh root@<ip>
git clone <repo> cros && cd cros
cp .env.example .env && nano .env          # fill in section 2
sudo sh scripts/deploy.sh
```

`deploy.sh` installs Docker, installs Tailscale, makes a swapfile, checks
`.env` **by key name** against `.env.example` (a missing key is a default
applied in silence, which has cost this project five sessions), builds,
migrates and starts. It refuses to run if `docker-compose.override.yml` is
present — that file publishes Postgres and MinIO, which is right behind a
laptop's loopback and wrong on a public host.

The swapfile matters more here than it did on a 12 GB box: the ceilings in
`docker-compose.prod.yml` sum to more than 4 GB on purpose, because a
`limits.memory` is a ceiling and not a reservation. Two gigabytes of swap is
the difference between a slow render and a dead Postgres.

Then, as it tells you:

```sh
sudo tailscale up
sudo tailscale serve --bg 8000
```

The dashboard is now at the `https://…ts.net` URL Tailscale prints, on your
tailnet and nowhere else. Install Tailscale on your phone with the same
account; the URL just works.

---

## 4. The laptop, after the move

**Leave the laptop stack down**, except when you are running the test suite.

This used to open with a warning about two `control` containers long-polling
one bot token and stealing each other's updates - half the presses reaching the
server, half reaching a sleeping laptop, nothing reporting an error anywhere.
That failure is gone with the transport: the board is pull, so a second stack
running is a second stack idling, not a split brain. Two of them writing to two
*databases* is still two systems, which is the reason below. The server is the system now; the laptop is a transcription worker
and a development machine.

---

## 5. Transcription needs a route back in

This is the gap the split creates, and it is not obvious until an asset parks.
`cli.assets --advance` runs on the laptop but it is a *database and object-store
client*, and on the server neither Postgres nor MinIO publishes a port at all.
There is nothing for it to talk to.

`docker-compose.tailnet.yml` is the opt-in overlay that publishes exactly those
two, **to the tailnet address and nowhere else**. On the server, once
`tailscale up` has run:

```sh
tailscale ip -4                  # 100.x.y.z
nano .env                        # TAILNET_IP=100.x.y.z
docker compose -f docker-compose.yml -f docker-compose.prod.yml \
               -f docker-compose.tailnet.yml up -d
```

**Never the public IP.** Neither service has authentication worth the name;
being reachable only from devices signed into the same tailnet is what stands
in for it. Compose refuses to start rather than binding every interface when the
variable is empty, which is the accident this would otherwise cause.

Then on the laptop, for that one command, point the two URLs at the tailnet
address — build them the way `scripts\check.ps1` builds the test URL rather
than editing `.env`:

```
CROS_DATABASE_URL=postgresql+psycopg://cros:<pw>@100.x.y.z:5432/cros
CROS_S3_ENDPOINT=http://100.x.y.z:9000
```

---

## 6. Backups, and the thing this deployment makes worse

On the laptop, `CROS_BACKUP_PATH` points at OneDrive — a different disk from
the database, which is the whole rule. On a single cloud box there is no second
disk, so `CROS_BACKUP_PATH=/var/lib/cros-backups` is a **copy, not a backup**:
one volume failure loses the database and its dumps together.

Fix it with one cron entry that pushes the dumps somewhere else:

```sh
# rclone configured against the operator's own Drive
0 4 * * * rclone sync /var/lib/cros-backups drive:cros-backups
```

Until that exists, the honest statement is that the server has no backup.
`docker compose exec backup /bin/sh /scripts/test_restore.sh` still proves the
dumps are restorable, which is the other half and is worth running once.

Keep `CROS_BACKUP_MEDIA_EXCLUDE=clips/*` on the server too, and on 40 GB it is
not optional: clips are the regenerable half — a clip is re-rendered from a plan
and the plans are in the dump — while `assets/*` is source footage fetched once
from links that go dead.

---

## 7. What to check a day later

```sh
curl -s http://127.0.0.1:8000/dashboard.json | head -40
docker compose -f docker-compose.yml -f docker-compose.prod.yml logs beat --tail 40
df -h /                                    # 40 GB is not a lot of clips
```

On the phone: `/attention` should answer, and `/credits` should show the
Anthropic balance ticking down. If the digest has never arrived, `CROS_NUDGE_ENABLED`
is not `true` in the server's `.env`.

The one number that says the move worked: `broken.sources` in
`dashboard.json` stays at `0` while the laptop is shut. That means briefs are
still arriving with nobody at the keyboard, which is the entire point.
