#!/usr/bin/env bash
# Re-read every brief whose spec predates the per-100k division.
#
# `cros.cli.review --reparse` takes one campaign and walks it from DEDUPED, so
# this is the loop around it: one campaign at a time, because the walk is ~19
# calls to the local 8B and two at once would just queue inside ollama.
#
# Order is deliberate - the sites that quote a per-100k rate first, worst rate
# first inside that, because those are the specs that are wrong rather than
# merely incomplete. A campaign already carrying a current parser version is
# skipped, so the pass is resumable: kill it and run it again.
#
# Usage: scripts/reparse_backlog.sh [max_campaigns]
set -uo pipefail

cd "$(dirname "$0")/.." || exit 1

LIMIT="${1:-0}"
LOG="${REPARSE_LOG:-reparse_$(date +%Y%m%d_%H%M%S).log}"
PSQL=(docker compose exec -T postgres psql -U cros -d cros -tAc)
CURRENT_VERSIONS="('1.3','s1.1')"

say() { printf '%s %s\n' "$(date +%H:%M:%S)" "$*" | tee -a "$LOG"; }

# Parked, current spec, parser version behind the bump. clipping.net first
# (it quotes per 100k), then the highest rate, which is the tell for a figure
# that was never divided.
ids=$("${PSQL[@]}" "
  select c.id
  from campaign_rules r join campaigns c on c.id = r.campaign_id
  where c.state = 'REVIEW_REQUIRED'
    and r.is_current
    and r.parser_version not in $CURRENT_VERSIONS
  order by
    (c.source = 'listing:clipping.net') desc,
    coalesce((r.rules_spec->'payout'->>'rate')::numeric, 0) desc
" | tr -d '\r')

total=$(printf '%s\n' "$ids" | grep -c .)
say "reparse: $total campaigns behind $CURRENT_VERSIONS, limit=${LIMIT:-all}"

n=0
done_ok=0
failed=0
stalled=0
for id in $ids; do
  [ -n "$id" ] || continue
  n=$((n + 1))
  if [ "$LIMIT" -gt 0 ] && [ "$n" -gt "$LIMIT" ]; then
    say "reparse: stopping at the requested limit of $LIMIT"
    break
  fi

  # Re-checked per campaign rather than trusted from the list above: the list
  # was taken minutes or hours ago and the sweeper is also walking campaigns.
  version=$("${PSQL[@]}" "
    select r.parser_version from campaign_rules r
    where r.campaign_id = '$id' and r.is_current limit 1" | tr -d '\r')
  state=$("${PSQL[@]}" "select state from campaigns where id = '$id'" | tr -d '\r')
  case "$version" in
    1.3 | s1.1)
      say "[$n/$total] $id already at $version, skipped"
      continue
      ;;
  esac
  if [ "$state" != "REVIEW_REQUIRED" ]; then
    say "[$n/$total] $id is $state, not REVIEW_REQUIRED - reparse refuses it, skipped"
    continue
  fi

  say "[$n/$total] $id reparsing (was $version)"
  start=$(date +%s)
  if docker compose exec -T worker python -m cros.cli.review --reparse "$id" \
      --reason "Spec parsed under $version, before the per-100k division and before rate_basis_views existed: the rate on file may be a hundred times the rate the page quotes." \
      >>"$LOG" 2>&1; then
    took=$(( $(date +%s) - start ))
    # **The command exiting 0 is not the spec having moved.** A refused step -
    # ollama timing out on a loaded or cold machine, a rate the plausibility
    # check will not take at face value - is handled rather than raised, so the
    # walk reports itself and returns cleanly while the row on file is untouched.
    # Counted apart, because "93 reparsed" would otherwise include briefs that
    # nothing read.
    now_version=$("${PSQL[@]}" "
      select r.parser_version from campaign_rules r
      where r.campaign_id = '$id' and r.is_current limit 1" | tr -d '\r')
    now_state=$("${PSQL[@]}" "select state from campaigns where id = '$id'" | tr -d '\r')
    case "$now_version" in
      1.3 | s1.1)
        done_ok=$((done_ok + 1))
        after=$("${PSQL[@]}" "
          select 'rate=' || coalesce(r.rules_spec->'payout'->>'rate','-') || ' per ' ||
                 coalesce(r.rules_spec->'payout'->>'rate_basis_views','1000 (assumed)') ||
                 ' views'
          from campaign_rules r
          where r.campaign_id = '$id' and r.is_current limit 1" | tr -d '\r')
        say "[$n/$total] $id ok in ${took}s -> $now_version $after"
        ;;
      *)
        stalled=$((stalled + 1))
        say "[$n/$total] $id STALLED in ${took}s - still $now_version, now $now_state; a step was refused, see $LOG"
        ;;
    esac
  else
    failed=$((failed + 1))
    say "[$n/$total] $id FAILED in $(( $(date +%s) - start ))s (see $LOG)"
  fi
done

say "reparse: $done_ok reparsed, $stalled stalled, $failed failed, of $n considered"
# A stalled campaign is usually left at DEDUPED rather than back at
# REVIEW_REQUIRED, which puts it outside this pass's own filter: the sweeper
# picks those up by itself, and running this again will not.
if [ "$stalled" -gt 0 ]; then
  say "reparse: the $stalled stalled are waiting on the sweeper, at DEDUPED"
fi
