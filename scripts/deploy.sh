#!/bin/sh
# =============================================================================
# Bring CROS up on a fresh Ubuntu ARM box - a Hetzner CAX11 or anything like it.
#
#   ssh root@<ip>
#   git clone <repo> cros && cd cros
#   sudo sh scripts/deploy.sh
#
# Idempotent: run it again after a change and it installs nothing twice.
#
# **What it deliberately does not do.**
#
# It does not write `.env`. Every secret in that file is one a person has to
# fetch from a console they are logged into, and a script that generated
# placeholders would produce a stack that starts, looks healthy, and refuses
# every brief - which this project has already shipped once and spent a session
# finding. It stops and says which keys are missing instead.
#
# It does not open a firewall port. The API binds 127.0.0.1 and reaches a phone
# through `tailscale serve`; a rule that exposed 8000 would put an unauthenticated
# page carrying advertiser names and amounts on the public internet.
#
# It does not run `tailscale up`. That needs an interactive login against an
# account this script has no business holding, and it prints the command.
# =============================================================================
set -eu

REPO_DIR="$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)"
COMPOSE="docker compose -f docker-compose.yml -f docker-compose.prod.yml"

log() { printf '\n=== %s ===\n' "$1"; }

# --- 1. Docker ---------------------------------------------------------------

if ! command -v docker >/dev/null 2>&1; then
    log "Installing Docker"
    curl -fsSL https://get.docker.com | sh
    # So the login user can run compose without sudo on the next session.
    if [ -n "${SUDO_USER:-}" ]; then
        usermod -aG docker "$SUDO_USER"
        echo "Added $SUDO_USER to the docker group. Log out and back in for it to apply."
    fi
else
    echo "Docker is already installed."
fi

# --- 2. Tailscale ------------------------------------------------------------
#
# The whole private-network story. Installed here, connected by a person: the
# login is interactive and belongs to an account this script must not hold.

if ! command -v tailscale >/dev/null 2>&1; then
    log "Installing Tailscale"
    curl -fsSL https://tailscale.com/install.sh | sh
else
    echo "Tailscale is already installed."
fi

# --- 3. Swap -----------------------------------------------------------------
#
# 4 GB of RAM and no swap is a box that OOM-kills a container rather than
# slowing down, and the ceilings in `docker-compose.prod.yml` sum to more than
# 4 GB on purpose - a limit is a ceiling, not a reservation. Two gigabytes is
# cheap insurance on a 40 GB disk, and it is the difference between a slow
# render and a dead Postgres.

if [ ! -f /swapfile ]; then
    log "Creating a 2 GB swapfile"
    fallocate -l 2G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile >/dev/null
    swapon /swapfile
    grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >>/etc/fstab
else
    echo "A swapfile already exists."
fi

# --- 4. The environment ------------------------------------------------------
#
# Checked by *name* against `.env.example`, not by value. A key that is present
# and empty is a key pydantic fills with its default in silence, and the only
# symptom is a refusal three steps later naming a line the file does not
# contain. This project has been caught by that five times.

log "Checking .env"

if [ ! -f "$REPO_DIR/.env" ]; then
    echo "No .env. Copy .env.example to .env and fill it in:"
    echo "    cp .env.example .env && nano .env"
    echo
    echo "Every secret in it has to be re-issued for this machine anyway - the"
    echo "point of moving here was to stop running on a laptop, and a secret"
    echo "copied from the laptop is a secret that exists in two places."
    exit 1
fi

missing=""
for key in $(grep -oE '^#?[[:space:]]*[A-Z0-9_]+=' "$REPO_DIR/.env.example" | sed 's/^#[[:space:]]*//; s/=$//' | sort -u); do
    grep -q "^${key}=" "$REPO_DIR/.env" || missing="$missing $key"
done

if [ -n "$missing" ]; then
    echo "These keys are in .env.example and missing from .env:"
    for key in $missing; do echo "  $key"; done
    echo
    echo "A missing key is not an error at start-up - it is a default applied in"
    echo "silence. Add them, then run this again."
    exit 1
fi

# CROS_BACKUP_PATH has no default and stops compose dead. On this box there is
# no external drive, so the honest reading of "not the same disk" is: keep the
# dumps, and get them off the machine yourself.
if ! grep -qE '^CROS_BACKUP_PATH=.+' "$REPO_DIR/.env"; then
    echo "CROS_BACKUP_PATH is empty. On this host use a directory:"
    echo "    CROS_BACKUP_PATH=/var/lib/cros-backups"
    echo
    echo "Note what that costs: the dumps then live on the same volume as the"
    echo "database, which is a copy rather than a backup. Sync them off the box"
    echo "(rclone to a Drive folder, or scp on a cron) before you rely on them."
    exit 1
fi

backup_path="$(grep -E '^CROS_BACKUP_PATH=' "$REPO_DIR/.env" | head -n 1 | cut -d= -f2-)"
mkdir -p "$backup_path"

echo ".env carries every key .env.example names."

# --- 5. Up -------------------------------------------------------------------

if [ -f "$REPO_DIR/docker-compose.override.yml" ]; then
    echo
    echo "REFUSING: docker-compose.override.yml exists on this machine."
    echo "It publishes Postgres and MinIO, which is right on a laptop behind a"
    echo "loopback bind and wrong on a public host. Delete it and run again."
    exit 1
fi

log "Building"
cd "$REPO_DIR"
$COMPOSE build

log "Migrating"
$COMPOSE run --rm api python -m alembic upgrade head

log "Starting"
$COMPOSE up -d

log "Waiting for readiness"
for _ in $(seq 1 30); do
    if curl -fsS http://127.0.0.1:8000/ready >/dev/null 2>&1; then
        curl -fsS http://127.0.0.1:8000/ready
        echo
        break
    fi
    sleep 2
done

# --- 6. What is left for a person --------------------------------------------

cat <<'NEXT'

=== Two things left, and both need you rather than this script ===

1. Join the tailnet, and publish the dashboard on it only:

     sudo tailscale up
     sudo tailscale serve --bg 8000

   `tailscale serve` proxies to the loopback port the API already binds. The
   dashboard is then reachable from your phone at the https URL it prints, on
   your tailnet and nowhere else. Nothing is opened to the internet, which is
   what lets the page keep having no password.

2. Check what is running by itself:

     docker compose -f docker-compose.yml -f docker-compose.prod.yml logs beat
     curl -s http://127.0.0.1:8000/dashboard.json | head -40

   The sweeper, the metrics collector and the brief poller are on by default in
   .env. If the `beat` log shows no schedule, they are switched off there.

NEXT
