#!/usr/bin/env bash
# Re-parse every campaign whose brief was rewritten under its spec.
#
# **Why not `reparse_backlog.sh`.** That script's list is "campaigns behind the
# current parser version", and on 2026-10-04 it answered `0 campaigns behind`
# against 140 that needed re-parsing. Nothing is behind: the parser version did
# not move. What moved is `raw_brief` - the refetch passes rewrote 159 of them -
# so the spec on file was derived from text that no longer exists. A version
# check cannot see that, and this list is the state instead: everything sitting
# at DEDUPED, which is where `refetch_brief` put them.
#
# One campaign per invocation, like `reparse_backlog.sh`, so the pass is
# resumable: kill it and run it again. A campaign that reaches REVIEW_REQUIRED
# drops out of the list by itself.
#
# Measured 2026-10-04 on `claude-opus-5`: ~18s per campaign end to end, of which
# ~8.5s is the model and the rest is process wiring. The local model's median was
# 465s. So this is ~40 minutes for 140 campaigns and about $7, against the ~23
# hours the sweeper would take at `CROS_SWEEPER_BATCH_SIZE=1`.
#
# A fresh process per campaign pays that wiring cost 140 times. Kept anyway: it
# is what makes the pass resumable and what keeps one campaign's failure from
# ending the pass, and 3.5s of import is cheaper than either.
#
# Usage: scripts/_reparse_rewritten_briefs_20261004.sh [max_campaigns]
set -uo pipefail

cd "$(dirname "$0")/.." || exit 1

LIMIT="${1:-0}"
LOG="${REPARSE_LOG:-reparse_rewritten_$(date -u +%Y%m%d).log}"
PY=".venv/Scripts/python.exe"
REASON="re-parse on the hosted model: the 2026-10-04 refetch rewrote this brief and the spec on file was derived from the text it replaced"

stamp() { date -u +%H:%M:%S; }
say() { echo "$(stamp) $*" | tee -a "$LOG"; }

ids=$(docker compose exec -T postgres psql -U cros -d cros -tAc \
  "SELECT id FROM campaigns WHERE state='DEDUPED' ORDER BY state_changed_at;" | tr -d '\r')

total=$(printf '%s\n' "$ids" | grep -c . || true)
[ "$LIMIT" -gt 0 ] && ids=$(printf '%s\n' "$ids" | head -n "$LIMIT")
planned=$(printf '%s\n' "$ids" | grep -c . || true)
say "reparse: $planned of $total DEDUPED campaign(s)"

n=0
reparsed=0
stalled=0
failed=0
for id in $ids; do
  [ -z "$id" ] && continue
  n=$((n + 1))
  started=$(date +%s)
  out=$("$PY" -m cros.cli.review --reparse "$id" --reason "$REASON" 2>&1)
  rc=$?
  took=$(($(date +%s) - started))
  # The walk prints its own transition line; everything else is JSON events.
  moved=$(printf '%s' "$out" | grep -oE '[A-Z_]+ -> [A-Z_]+' | tail -1)
  # **The whole id, not a prefix.** `reparse_backlog.sh` abbreviates to eight
  # characters and that is unreadable here: the keys are UUIDv7, so they are
  # time-ordered, and campaigns found in one sweep share their leading hex.
  # Measured 2026-10-04 - `01a0d976` is the prefix of **25** campaigns, so a
  # three-campaign test printed the same label three times and looked like a loop
  # re-processing one row. A log that cannot tell two campaigns apart is a log
  # that will be misread.
  if [ "$rc" -ne 0 ]; then
    failed=$((failed + 1))
    say "  [$n/$planned] $id FAILED in ${took}s"
    printf '%s\n' "$out" | tail -3 >> "$LOG"
  elif [ -n "$moved" ]; then
    reparsed=$((reparsed + 1))
    say "  [$n/$planned] $id ok in ${took}s -> $moved"
  else
    # No transition printed: the walk refused or the campaign had already moved.
    # Not a failure - a stall, which the next pass picks up.
    stalled=$((stalled + 1))
    say "  [$n/$planned] $id STALLED in ${took}s"
  fi
done

say "reparse: $reparsed reparsed, $stalled stalled, $failed failed, of $n considered"
