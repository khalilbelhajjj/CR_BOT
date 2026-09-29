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
# **Two states, because a stall leaves the campaign in the other one.** A walk
# that stops inside the parse - ollama unreachable, a step refused - leaves the
# campaign at DEDUPED, and a list of REVIEW_REQUIRED cannot see it. So for
# three sessions "resumable" was true of the campaigns that succeeded and false
# of the ones that did not, which is the wrong way round: every stall dropped a
# campaign out of the pass that would have retried it, onto the sweeper's
# four-row window. DEDUPED is taken too, and `--reparse` resumes rather than
# refuses there.
#
# A DEDUPED campaign is only taken once it has sat for $STALE_MINUTES. Before
# that it may be one the sweeper or another pass is walking this minute, and
# walking it twice costs five more calls to the local model and ends with the
# loser stopping on a transition that no longer applies.
#
# Usage: scripts/reparse_backlog.sh [max_campaigns]
set -uo pipefail

cd "$(dirname "$0")/.." || exit 1

LIMIT="${1:-0}"
LOG="${REPARSE_LOG:-reparse_$(date +%Y%m%d_%H%M%S).log}"
PSQL=(docker compose exec -T postgres psql -U cros -d cros -tAc)
CURRENT_VERSIONS="('1.3','s1.1')"
#: How long a campaign has to have been sitting at DEDUPED before this pass
#: treats it as abandoned rather than in flight. A sectioned parse is five calls
#: at 60-220s each, so a walk in progress is minutes old, never half an hour.
STALE_MINUTES="${STALE_MINUTES:-30}"

say() { printf '%s %s\n' "$(date +%H:%M:%S)" "$*" | tee -a "$LOG"; }

# Parked or stalled, current spec, parser version behind the bump. clipping.net
# first (it quotes per 100k), then the highest rate, which is the tell for a
# figure that was never divided.
ids=$("${PSQL[@]}" "
  select c.id
  from campaign_rules r join campaigns c on c.id = r.campaign_id
  where r.is_current
    and r.parser_version not in $CURRENT_VERSIONS
    and (
      c.state = 'REVIEW_REQUIRED'
      or (c.state = 'DEDUPED'
          and c.state_changed_at < now() - interval '$STALE_MINUTES minutes')
    )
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
  # State and "has it settled" in one question, because the second is only
  # meaningful for the first's DEDUPED answer and asking twice invites the two
  # to be read at different moments.
  now=$("${PSQL[@]}" "
    select state || '|' ||
           (state_changed_at < now() - interval '$STALE_MINUTES minutes')
    from campaigns where id = '$id'" | tr -d '\r')
  state="${now%%|*}"
  settled="${now##*|}"
  case "$version" in
    1.3 | s1.1)
      say "[$n/$total] $id already at $version, skipped"
      continue
      ;;
  esac
  case "$state" in
    REVIEW_REQUIRED) ;;
    DEDUPED)
      # Hours can pass between the list above and this line, so the window is
      # re-read here rather than trusted from the query that chose the campaign.
      if [ "$settled" != "t" ]; then
        say "[$n/$total] $id reached DEDUPED inside the last ${STALE_MINUTES}m - something may be walking it, skipped"
        continue
      fi
      ;;
    *)
      say "[$n/$total] $id is $state, which this pass does not move, skipped"
      continue
      ;;
  esac

  if [ "$state" = "DEDUPED" ]; then
    say "[$n/$total] $id resuming from DEDUPED (was $version, a stall left it there)"
  else
    say "[$n/$total] $id reparsing (was $version)"
  fi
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
# REVIEW_REQUIRED. That used to put it outside this pass's own filter, so the
# sweeper was its only way back; the selection above takes DEDUPED now, so
# running this again in half an hour is what retries them.
if [ "$stalled" -gt 0 ]; then
  say "reparse: the $stalled stalled are at DEDUPED; re-run this in ${STALE_MINUTES}m and it will pick them up"
fi
