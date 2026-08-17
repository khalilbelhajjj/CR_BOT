"""Global kill switch contract (SPEC 31).

Three properties make this switch trustworthy, and all three are easy to get
wrong:

1. **It is persisted in Postgres, not Redis.** Redis is a broker and a cache,
   never a source of truth (SPEC 32). A switch that evaporates on eviction is
   not a safety mechanism.
2. **It is checked at execution time, not at enqueue time.** Work queued before
   the switch was thrown must still refuse to run when the worker picks it up -
   that is the entire scenario the switch exists for.
3. **Resume is explicit and human.** Nothing re-enables the system
   automatically, on a timer or on a restart.

The state lives behind a port so the domain can reason about it without
importing SQLAlchemy; the implementation is in
``cros.infrastructure.postgres.kill_switch``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol, runtime_checkable

#: Key of the row in ``system_flags`` holding the switch.
KILL_SWITCH_FLAG: Final[str] = "kill_switch"


@dataclass(frozen=True, slots=True)
class KillSwitchState:
    active: bool
    reason: str | None = None
    actor: str | None = None
    changed_at: datetime | None = None

    @staticmethod
    def inactive() -> KillSwitchState:
        return KillSwitchState(active=False)


@runtime_checkable
class KillSwitch(Protocol):
    def state(self) -> KillSwitchState: ...

    def is_active(self) -> bool: ...

    def activate(self, *, reason: str, actor: str) -> KillSwitchState:
        """Engage the switch. Idempotent: activating twice is not an error."""
        ...

    def deactivate(self, *, reason: str, actor: str) -> KillSwitchState:
        """Release the switch. Requires an explicit human actor."""
        ...


#: Operations that must consult the switch before executing. Anything that
#: spends money, touches an external platform, or moves an entity toward
#: publication belongs here.
CRITICAL_OPERATIONS: Final[frozenset[str]] = frozenset(
    {
        "publish_post",
        "submit_post",
        "prepare_assisted_package",
        "generate_clip",
        "render_video",
        "synthesize_voice",
        "render_avatar",
        "call_llm",
        # Reaches out to a host the operator named and writes what comes back
        # into object storage: an external platform and a resource cost, which
        # is both halves of the criterion above.
        "ingest_asset",
        "transcribe_asset",
        # Spends nothing - the detector is pure arithmetic over a transcript
        # already paid for - but it is the step that turns a stored video into
        # a queue of things to cut, and an operator who throws the switch
        # expects the content pipeline to stop advancing, not merely to stop
        # paying. The same reasoning as advance_campaign_gate below.
        "detect_moments",
        "request_video_review",
        "approve_video",
        "activate_campaign",
        # The campaign gates spend nothing and touch no external platform, but
        # each one moves a campaign a step closer to publication - which is the
        # criterion above. An operator who throws the switch expects the
        # pipeline to stop advancing, not merely to stop paying.
        "advance_campaign_gate",
    }
)


def is_critical(operation: str) -> bool:
    return operation in CRITICAL_OPERATIONS
