#!/usr/bin/env bash
# A frozen copy. Release campaigns parked by the *old* rule into the gates.
#
# **Why a pass at all.** Until 2026-10-09 `_finish_parse` parked every spec with
# an unmapped clause one step before `PARSED -> ETHICAL_REVIEW`, which on this
# base was 195 campaigns of 196. The code no longer does that, but the campaigns
# already parked do not re-parse themselves, and `pipeline.STEPS` has no
# `REVIEW_REQUIRED` entry - correctly, a park waits for a human. So each one
# needs the one transition a human owes it, and this pass is that human saying
# the same sentence 127 times.
#
# **It transitions and does not walk.** `rerun_gates` moves REVIEW_REQUIRED ->
# ETHICAL_REVIEW and nothing else; the sweeper then walks each campaign at its
# own pace, inside the stack, where ollama is reachable and where a host shell
# dying does not cost the work. ~10 minutes of local model a campaign, free. A
# foreground walk over 127 campaigns would be a day of a machine that already
# killed one walk for memory.
#
# **Run it inside the stack.** `cros.cli.review` on the host cannot reach ollama
# (`host.docker.internal` does not resolve there) and `--rerun` walks as well as
# transitions, which is why this calls `rerun_gates` directly.
#
# Usage: docker compose exec -T api bash scripts/_release_pass_20261009.sh [max]
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

LIMIT="${1:-0}"
LOG="${RELEASE_LOG:-release_gates_$(date -u +%Y%m%d).log}"

stamp() { date -u +%H:%M:%S; }
say() { echo "$(stamp) $*" | tee -a "$LOG"; }

REASON="released into the gates by the 2026-10-09 rule change: this campaign was parked by the parse before any gate saw it, because its spec has unmapped clauses, and the gates are now asked first. Nothing is claimed about those clauses and nothing is overridden - every gate runs and may park it again."

ids=$(python - "$LIMIT" <<'PY'
import sys
from sqlalchemy import select
from cros.core.domain.enums import CampaignState
from cros.infrastructure.postgres.models import Campaign
from cros.infrastructure.postgres.session import session_scope

limit = int(sys.argv[1])
with session_scope() as session:
    rows = session.execute(
        select(Campaign.id)
        .where(Campaign.state == CampaignState.REVIEW_REQUIRED.value)
        .order_by(Campaign.state_changed_at)
    ).scalars().all()
for row in rows[: limit or None]:
    print(row)
PY
)

planned=$(printf '%s\n' "$ids" | grep -c . || true)
say "release: $planned campaign(s) parked at REVIEW_REQUIRED"

n=0
released=0
refused=0
for id in $ids; do
  [ -z "$id" ] && continue
  n=$((n + 1))
  out=$(python - "$id" "$REASON" <<'PY' 2>&1
import sys, uuid
from cros.core.domain.events import Actor
from cros.infrastructure.workers.campaign_tasks import rerun_gates

result = rerun_gates(uuid.UUID(sys.argv[1]), reason=sys.argv[2], actor=Actor.human("cli"))
print("STATE", result["state"])
PY
)
  if printf '%s' "$out" | grep -q "STATE ETHICAL_REVIEW"; then
    released=$((released + 1))
    say "  [$n/$planned] $id -> ETHICAL_REVIEW"
  else
    refused=$((refused + 1))
    say "  [$n/$planned] $id REFUSED"
    printf '%s\n' "$out" | grep -v '"event"' | tail -3 >> "$LOG"
  fi
done

say "release: $released released, $refused refused, of $n considered"
say "the sweeper walks them from here; watch with: docker compose logs worker --since 20m | grep sweeper.tick"
