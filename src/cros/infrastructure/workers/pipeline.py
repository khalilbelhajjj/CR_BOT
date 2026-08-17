"""Walking one campaign as far as it can go on its own (SPEC 5, SPEC 16).

Until M5 the seven pipeline steps existed but nothing joined them up: the
integration suite called them in sequence and the CLI called the last one. That
was a deliberate omission - M2 did not smuggle in an orchestrator - but it left
the control plane with buttons it could not honour. "Re-parse the brief" that
moves a campaign to ``DEDUPED`` and leaves it there is not a re-parse.

So: one function, :func:`advance`, that runs whatever step the campaign's
current state calls for, and keeps going until it reaches a state no step
handles. Those states are exactly the interesting ones - a terminal outcome, or
a place where a human is owed a decision.

Three things it is not:

* **Not a scheduler.** Nothing calls it on a timer. It runs because a human
  pressed a button or typed a command, which is the only reason anything in
  CROS moves today. A sweeper over stalled campaigns is still unbuilt, and
  still deliberate.
* **Not a transaction.** Each step commits on its own, exactly as it does when
  called individually. A crash mid-walk leaves the campaign in whatever state
  the last completed step reached, which is a state the machine knows and this
  function can resume from.
* **Not a retry loop.** A step that raises stops the walk. The campaign keeps
  the state the failed step left it in, the error reaches the caller, and a
  human decides what to do. Retrying a gate that just refused would be an
  excellent way to spend money on the same refusal repeatedly.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from cros.core.domain.enums import CampaignState, ContentType
from cros.core.errors import CrosError
from cros.core.logging import get_logger
from cros.core.risk import RiskContext
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.models import Campaign
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.workers.campaign_tasks import (
    check_eligibility_campaign_guarded,
    dedupe_campaign_guarded,
    ethical_review_campaign_guarded,
    legal_review_campaign_guarded,
    parse_campaign_guarded,
    resume_ethical_review_guarded,
    risk_review_campaign_guarded,
    score_campaign_guarded,
)
from cros.infrastructure.workers.celery_app import celery_app

logger = get_logger(__name__)


# =============================================================================
# Publishing capability
#
# The risk gate asks a question this build cannot answer on its own: is there
# an authorised path to publish on the target platforms? That depends on which
# publisher adapters exist, and none do - it is open question 4, and it is what
# decides whether distribution can be automatic at all.
#
# There are three things to do about that and only one of them is honest.
#
#   Pass OFFICIAL_API           a fabricated capability. The campaign sails
#                               through a gate that exists to stop exactly this.
#   Pass UNSUPPORTED            literally true today, and terminal: every
#                               campaign reaches REJECTED_RISK, which is a
#                               permanent verdict recorded because a milestone
#                               has not shipped yet.
#   Refuse to run the step      the campaign stays parked in RISK_REVIEW, the
#                               walk says why, and nothing is decided on
#                               information nobody has.
#
# So the capability must be declared explicitly, exactly like the providers in
# ``campaign_tasks``. Unset means the walk stops at the risk gate rather than
# guessing in either direction.
# =============================================================================

_publishing: RiskContext | None = None


def configure_publishing(context: RiskContext) -> None:
    """Declare what publishing paths actually exist. M6 will own this call."""
    global _publishing
    _publishing = context


def reset_publishing() -> None:
    """Unset the capability, so the risk gate refuses again. Tests and shutdown."""
    global _publishing
    _publishing = None


#: What to run for a campaign sitting in each state.
#:
#: ``PARSED`` and ``ETHICAL_REVIEW`` are two entries for one gate, and the
#: difference between them is where the campaign already is. From ``PARSED``
#: the gate does its own entry transition; from ``ETHICAL_REVIEW`` that
#: transition has already happened - a human released a parked campaign into
#: the gate, or a crash left it there - and repeating it would be refused.
#:
#: Every state absent from this table is a stopping point, and each one is a
#: different reason to stop:
#:
#:   RECOMMENDED / REVIEW_REQUIRED / MANUAL_JOIN_REQUIRED   a human is owed a
#:                                                          decision
#:   ACTIVE                                                 M6's work, not M5's
#:   every terminal state                                   nothing follows
#:
#: A state that should advance but is missing here shows up as a campaign that
#: stops moving, which is why :func:`stops_at` is asserted against the state
#: machine in the tests rather than trusted.
STEPS: Final[Mapping[str, Callable[[uuid.UUID], dict[str, Any]]]] = {
    CampaignState.DISCOVERED: dedupe_campaign_guarded,
    CampaignState.DEDUPED: parse_campaign_guarded,
    CampaignState.PARSED: ethical_review_campaign_guarded,
    CampaignState.ETHICAL_REVIEW: resume_ethical_review_guarded,
    # No content types passed: the legal gate's own default is "whatever the
    # brief permits, and failing that the types that need no rights grant",
    # which is a better answer than anything this module could assemble.
    CampaignState.LEGAL_REVIEW: legal_review_campaign_guarded,
    CampaignState.RISK_REVIEW: lambda cid: _risk_step(cid),
    CampaignState.ELIGIBILITY_CHECK: check_eligibility_campaign_guarded,
    CampaignState.SCORING: score_campaign_guarded,
}

#: Ceiling on one walk. The pipeline is eight steps at its longest, so anything
#: past this is a cycle - a campaign bouncing between two states - and the walk
#: should stop and say so rather than run until something else breaks.
MAX_STEPS: Final[int] = 12


@dataclass(frozen=True, slots=True)
class Walk:
    """What one call to :func:`advance` did."""

    campaign_id: uuid.UUID
    started_in: str
    finished_in: str
    #: Every state the campaign passed through, starting with the one it was
    #: in when the walk began.
    visited: tuple[str, ...]
    #: Set when a step raised. The campaign keeps whatever state that step left.
    error: str | None = None

    @property
    def moved(self) -> bool:
        return self.started_in != self.finished_in

    def summary(self) -> str:
        path = " -> ".join(self.visited) if self.moved else f"stayed in {self.started_in}"
        return f"{path}, then stopped: {self.error}" if self.error else path


def advance(campaign_id: uuid.UUID, *, max_steps: int = MAX_STEPS) -> Walk:
    """Run steps until the campaign reaches one nothing handles.

    Never raises for a campaign that simply has nowhere to go: "already
    RECOMMENDED" is an answer, not an error. A step that fails does stop the
    walk, and its message is carried on the result rather than thrown, because
    the caller is usually a control-plane press that has already committed and
    needs something to tell the operator.
    """
    started = current_state(campaign_id)
    state = started
    visited: list[str] = [started]

    for _ in range(max_steps):
        step = STEPS.get(state)
        if step is None:
            break
        try:
            step(campaign_id)
        except CrosError as exc:
            logger.warning(
                "pipeline.step_refused",
                campaign_id=str(campaign_id),
                state=state,
                code=exc.code,
                error=str(exc),
            )
            stopped_in = current_state(campaign_id)
            if stopped_in != visited[-1]:
                visited.append(stopped_in)
            return Walk(campaign_id, started, stopped_in, tuple(visited), str(exc))

        state = current_state(campaign_id)
        if state in visited:
            # Not an error state, but not progress either: something moved the
            # campaign back where it had already been, and running the same
            # step again would do it for ever.
            logger.warning(
                "pipeline.cycle_detected",
                campaign_id=str(campaign_id),
                state=state,
                visited=visited,
            )
            break
        visited.append(state)
    else:
        logger.warning("pipeline.step_limit_reached", campaign_id=str(campaign_id), state=state)

    return Walk(campaign_id, started, state, tuple(visited))


def stops_at(state: str) -> bool:
    """True when nothing in the pipeline advances a campaign in ``state``."""
    return state not in STEPS


def _risk_step(campaign_id: uuid.UUID) -> dict[str, Any]:
    """The risk gate, or a refusal to answer it without a publishing capability."""
    if _publishing is None:
        raise CrosError(
            "No publishing capability is declared, so the risk gate cannot be "
            "answered without inventing one",
            remediation=(
                "call pipeline.configure_publishing(RiskContext(publish_mode=...)) "
                "once a publisher adapter exists (M6)"
            ),
            campaign_id=str(campaign_id),
        )
    return risk_review_campaign_guarded(campaign_id, _brief_types(campaign_id), _publishing)


def _brief_types(campaign_id: uuid.UUID) -> tuple[ContentType, ...]:
    """The content types the brief permits.

    The *right* input here is the set the legal gate cleared, which is computed
    at that gate and survives only in its event payload - the same known gap
    that makes ``score_campaign`` price over a superset. Until
    ``cleared_content_types`` is persisted, the brief's own list is the closest
    honest answer, and it errs the safe way: assessing more types can only
    raise a risk level, never lower one.

    An empty tuple means the brief named no types, and it is passed through as
    an empty tuple rather than expanded to "all of them" - the gates read that
    as "nothing type-specific to check", which is what an unstated list is.
    """
    with session_scope() as session:
        row = campaign_rules_store.current(session, campaign_id)
        if row is None:
            return ()
        return campaign_rules_store.spec_of(row).content.allowed_content_types


def current_state(campaign_id: uuid.UUID) -> str:
    with session_scope() as session:
        campaign = session.get(Campaign, campaign_id)
        if campaign is None:
            raise CrosError(
                "campaign not found", entity_type="campaign", entity_id=str(campaign_id)
            )
        return str(campaign.state)


@celery_app.task(name="cros.critical.advance_campaign")
def advance_campaign_task(campaign_id: str) -> dict[str, Any]:
    """The control plane's way of saying "carry on from here".

    Each individual step is already guarded by the kill switch, so this task
    adds no guard of its own: a switch thrown mid-walk stops the next step, and
    the walk reports where the campaign got to.
    """
    walk = advance(uuid.UUID(campaign_id))
    return {
        "campaign_id": str(walk.campaign_id),
        "started_in": walk.started_in,
        "finished_in": walk.finished_in,
        "visited": list(walk.visited),
        "error": walk.error,
    }
