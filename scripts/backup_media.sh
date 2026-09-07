#!/bin/sh
# =============================================================================
# One object-store backup (SPEC 32).
#
# `mc mirror` against the S3 API, not a copy of MinIO's data directory. The
# directory is MinIO's own on-disk format - restoring it means restoring a
# *specific MinIO version's* layout, with the server stopped, and hoping the
# format has not moved. What the mirror produces instead is the objects
# themselves, in a plain directory tree, readable by anything and restorable
# with the same one-line command that made them.
#
# --- Why nothing is ever deleted from the mirror -----------------------------
#
# `--remove` is deliberately absent, and it is safe to leave absent because of
# a property of the system rather than an assumption about it: **nothing in
# CROS ever deletes an object.** `StorageProvider.delete` exists on the port
# and no code path calls it, and every key is scoped by a UUID
# (`assets/<asset-id>/source`, `clips/<clip-id>/clip.mp4`), so no key is ever
# written twice either.
#
# The store is therefore append-only in practice, which makes the two failure
# modes of a mirror moot: there is nothing to propagate and nothing to lose.
# It also means a mirror that *could* delete would only ever be a way to lose
# data - if that property ever changes, this comment is the thing to re-read
# before adding the flag.
#
# --- What to drop first if the disk fills ------------------------------------
#
# `BACKUP_MEDIA_EXCLUDE` takes an `mc` pattern, and the honest answer to "which
# half do I drop" is not the obvious one. `clips/*` is the *regenerable* half:
# a clip is re-rendered from a plan, and the plans live in PostgreSQL, which is
# dumped beside this. `assets/*` is the source footage, fetched once from a
# brief's own links, and those links go dead. So drop clips, never assets.
# =============================================================================
set -eu

BACKUP_DIR="${BACKUP_DIR:-/backups}"
BUCKET="${CROS_S3_BUCKET:-cros-media}"
EXCLUDE="${BACKUP_MEDIA_EXCLUDE:-}"
target_dir="${BACKUP_DIR}/media"

mkdir -p "${target_dir}"

echo "{\"event\":\"backup_media.start\",\"bucket\":\"${BUCKET}\",\"target\":\"${target_dir}\"}"

# Re-set on every run rather than once at start: this container restarts, and an
# alias configured in a previous life is not configured in this one.
mc alias set cros "${CROS_S3_ENDPOINT:-http://minio:9000}" \
    "${MINIO_ROOT_USER}" "${MINIO_ROOT_PASSWORD}" >/dev/null

if [ -n "${EXCLUDE}" ]; then
    set -- --exclude "${EXCLUDE}"
else
    set --
fi

# `mc mirror` skips objects already present with the same size, so every run
# after the first copies only what is new. That is what makes this affordable
# to run as often as the database dump.
if mc mirror --quiet "$@" "cros/${BUCKET}" "${target_dir}"; then
    # `mc ls`, not `find`: this runs in the `minio/mc` image, which carries no
    # findutils. `find` here reported "objects":0 after mirroring 2.45 GiB -
    # a log line that says the backup did nothing is worse than no log line,
    # because it is the line somebody checks to decide the backup is broken.
    objects="$(mc ls --recursive "${target_dir}" 2>/dev/null | wc -l | tr -d ' ')"
    bytes="$(du -sk "${target_dir}" | cut -f1)"
    echo "{\"event\":\"backup_media.done\",\"objects\":${objects},\"kilobytes\":${bytes}}"
else
    echo "{\"event\":\"backup_media.failed\",\"reason\":\"mc mirror returned non-zero\"}" >&2
    exit 1
fi
