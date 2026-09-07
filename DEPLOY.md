# Putting CROS on a machine that is always on

The laptop is not always on, and everything CROS does by itself — polling for
briefs, measuring what posts got, telling you something broke — only happens
while it is. This moves the always-on half to a box that costs nothing, and
leaves on the laptop the one thing that has to stay there.

`scripts/deploy.sh` does the machine. This does the two things a script cannot:
getting the box, and re-issuing the secrets.

---

## What runs where, and why the split is not a compromise

| | Where | Why |
|---|---|---|
| Postgres, Redis, MinIO | server | state, and it has to survive the laptop being shut |
| Brief polling, gates, scoring | server | this is the part that must not wait for you |
| Telegram control plane, the nudge | server | a notification from a machine that is off is not a notification |
| Measurement, reconciliation | server | view counts are read on a schedule or not at all |
| Dashboard | server | reachable from the phone over Tailscale |
| Rendering (FFmpeg) | server | two ARM cores cut a 60-second vertical clip in well under a minute |
| **Transcription (Whisper)** | **laptop** | see below |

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

**Oracle Cloud Always Free.** 2 ARM cores, 12 GB RAM, 200 GB disk, 24/7, $0
forever. It is the only free tier with enough memory to run this; Google's
always-free `e2-micro` is 1 GB and cannot hold Postgres, Redis, MinIO and a
worker at once, and Render/Railway/Fly free tiers sleep, which kills the
Telegram long-poll and the scheduler.

Three things to know before you rely on it — all real, none fatal:

* **Oracle halved the free allowance in June 2026** (4 cores/24 GB → 2/12 GB)
  with no announcement. They can do it again. Nothing here needs more than
  what is left, but do not build on the assumption that it grows.
* **An instance under 5% CPU for 24 hours is stopped automatically.** The
  `keepalive` service in `docker-compose.prod.yml` exists only for this. It is
  a hosting policy, not a CROS requirement; delete it on any other host.
* **ARM capacity is often unavailable** in popular regions. If the console says
  "Out of Capacity", pick a different availability domain or region, or retry —
  it frees up.

Create it with:

* Shape: **VM.Standard.A1.Flex**, 2 OCPU, 12 GB
* Image: **Ubuntu 22.04 (aarch64)**
* Boot volume: 100–200 GB
* **Do not open any ingress port.** Not 8000, not 80, not 443. Tailscale needs
  none, and the dashboard has no password precisely because nothing off-box can
  reach it.

Oracle asks for a card to verify identity. It is not charged for always-free
shapes.

---

## 2. The secrets, before anything is copied over

Everything in `.env` currently lives in plaintext on a laptop, and one of them
is known to have been written to logs. Moving the file as-is would put those
same secrets on a public host. Re-issue each one — it is also the moment the
Drive grant has to be redone anyway, because Google is already refusing it.

| Secret | Where | Note |
|---|---|---|
| `CROS_TELEGRAM_BOT_TOKEN` | BotFather → `/revoke` then `/token` | `httpx` logged this at INFO before that was fixed, and it was never rotated |
| `CROS_IMAP_PASSWORD` | Google account → App passwords | revoke the old one after |
| `CROS_DRIVE_REFRESH_TOKEN` | `python -m cros.cli.drive --authorize` | already dead — Google answers 400. Take the `drive.file` scope at the same time if you want CROS writing to Drive |
| `CROS_YOUTUBE_REFRESH_TOKEN` | `python -m cros.cli.youtube --authorize` | same OAuth client as Drive; one consent covers both |
| `CROS_ANTHROPIC_API_KEY` | console.anthropic.com | this key was once pasted into a chat |
| `CROS_CREDENTIAL_ENCRYPTION_KEY` | `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` | new key for the new host |
| `POSTGRES_PASSWORD`, `MINIO_ROOT_PASSWORD` | generate | never reuse the laptop's |

The Google consents open a browser and cannot be completed unattended. Run
those two on the laptop, then copy the resulting refresh tokens into the
server's `.env`.

---

## 3. The machine

```sh
ssh ubuntu@<ip>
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

Then, as it tells you:

```sh
sudo tailscale up
sudo tailscale serve --bg 8000
```

The dashboard is now at the `https://…ts.net` URL Tailscale prints, on your
tailnet and nowhere else. Install Tailscale on your phone with the same
account; the URL just works.

---

## 4. Backups, and the thing this deployment makes worse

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

---

## 5. What to check a day later

```sh
curl -s http://127.0.0.1:8000/dashboard.json | head -40
docker compose -f docker-compose.yml -f docker-compose.prod.yml logs beat --tail 40
```

On the phone: `/attention` should answer, and `/credits` should show the
Anthropic balance ticking down. If the digest has never arrived, `CROS_NUDGE_ENABLED`
is not `true` in the server's `.env`.

The one number that says the move worked: `broken.sources` in
`dashboard.json` stays at `0` while the laptop is shut. That means briefs are
still arriving with nobody at the keyboard, which is the entire point.
