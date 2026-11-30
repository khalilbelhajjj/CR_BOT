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
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Final

from cros.core.domain.enums import (
    AccountHealth,
    AssetState,
    CampaignState,
    ClipState,
    ContentType,
)
from cros.core.errors import CrosError
from cros.core.logging import get_logger
from cros.core.risk import RiskContext, resolve_targets
from cros.infrastructure.postgres.accounts import account_store
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.models import Asset, Campaign, Clip
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.postgres.walk_lock import claim_walk
from cros.infrastructure.workers.asset_tasks import (
    detect_moments_guarded,
    ingest_asset_guarded,
    transcribe_asset_guarded,
)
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
from cros.infrastructure.workers.clip_tasks import (
    cut_asset_guarded,
    generate_clip_guarded,
    qc_clip_guarded,
)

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
    """Declare what publishing paths actually exist.

    Only ``publish_mode`` is read from what is declared here, and that is the
    one field of a :class:`RiskContext` that genuinely belongs to the process:
    which publisher adapters are wired is a property of the running system, not
    of any brief. ``target_platforms`` and ``quarantined_accounts`` are built
    per campaign in :func:`risk_context_for` from the accounts table, because a
    constant there is a constant answer to two questions that have different
    answers for different campaigns.
    """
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
    # Scored, and then approved at once if a person already pressed Approve on
    # the parked card - the press that sent it back through the gates.
    CampaignState.SCORING: lambda cid: _score_then_honour(cid),
}

#: The front of :data:`STEPS`: dedupe and parse, and nothing that follows.
#:
#: **Its own table because these steps are cheap and the gates are not.** With
#: the rules parser a parse is milliseconds and free; an ethical walk is ten
#: minutes of local model. Swept together, the oldest-first window filled with
#: gate walks and a campaign discovered on 2026-10-11 was still ``DISCOVERED``
#: eleven days later - unread, unscored, off the board's figures - behind 114
#: campaigns waiting for the gate. The sweeper's ``intake`` kind walks this
#: table alone, in bigger batches, so a new campaign is read on the next tick.
INTAKE_STEPS: Final[Mapping[str, Callable[[uuid.UUID], dict[str, Any]]]] = {
    CampaignState.DISCOVERED: STEPS[CampaignState.DISCOVERED],
    CampaignState.DEDUPED: STEPS[CampaignState.DEDUPED],
}

#: Ceiling on one walk. The pipeline is eight steps at its longest, so anything
#: past this is a cycle - a campaign bouncing between two states - and the walk
#: should stop and say so rather than run until something else breaks.
MAX_STEPS: Final[int] = 12


@dataclass(frozen=True, slots=True)
class Walk:
    """What one call to :func:`advance` or :func:`advance_asset` did.

    ``entity_id`` rather than ``campaign_id``: the same walk drives the asset
    machine, and a field named after one of its two callers is a field that
    lies half the time.
    """

    entity_id: uuid.UUID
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
    return _walk(
        campaign_id,
        steps=STEPS,
        read_state=current_state,
        entity_type="campaign",
        max_steps=max_steps,
    )


def advance_intake(campaign_id: uuid.UUID, *, max_steps: int = MAX_STEPS) -> Walk:
    """Dedupe and parse, and stop at ``PARSED`` - the gates are the next walk's."""
    return _walk(
        campaign_id,
        steps=INTAKE_STEPS,
        read_state=current_state,
        entity_type="campaign",
        max_steps=max_steps,
    )


def stops_at(state: str) -> bool:
    """True when nothing in the pipeline advances a campaign in ``state``."""
    return state not in STEPS


def _walk(
    entity_id: uuid.UUID,
    *,
    steps: Mapping[str, Callable[[uuid.UUID], dict[str, Any]]],
    read_state: Callable[[uuid.UUID], str],
    entity_type: str,
    max_steps: int,
    claim: Callable[[str, uuid.UUID], AbstractContextManager[bool]] | None = None,
) -> Walk:
    """The walk itself, shared by the campaign and the asset pipelines.

    One implementation because there is one rule: run whatever the current state
    calls for, stop at a state nothing handles, stop on a refusal, and refuse to
    revisit a state. Two copies of that rule would drift, and the interesting
    behaviour - a refused step leaving the entity where the failure put it - is
    exactly the behaviour nobody would remember to copy correctly.

    **Claimed before the first step, not checked after it.** Two walks of one
    campaign both read ``DEDUPED``, both paid for the parse, and the second was
    refused only when it tried to write - see :mod:`walk_lock`. A walk that
    finds another one already running stops where it is and says so; the other
    walk is doing the same work and will report its own result.
    """
    with (claim or claim_walk)(entity_type, entity_id) as owned:
        if not owned:
            state = read_state(entity_id)
            logger.info(
                "pipeline.walk_already_running", entity_type=entity_type, entity_id=str(entity_id)
            )
            return Walk(
                entity_id,
                state,
                state,
                (state,),
                f"another worker is already advancing this {entity_type}; nothing was run twice",
            )
        return _walk_owned(
            entity_id,
            steps=steps,
            read_state=read_state,
            entity_type=entity_type,
            max_steps=max_steps,
        )


def _walk_owned(
    entity_id: uuid.UUID,
    *,
    steps: Mapping[str, Callable[[uuid.UUID], dict[str, Any]]],
    read_state: Callable[[uuid.UUID], str],
    entity_type: str,
    max_steps: int,
) -> Walk:
    started = read_state(entity_id)
    state = started
    visited: list[str] = [started]

    for _ in range(max_steps):
        step = steps.get(state)
        if step is None:
            break
        try:
            step(entity_id)
        except CrosError as exc:
            logger.warning(
                "pipeline.step_refused",
                entity_type=entity_type,
                entity_id=str(entity_id),
                state=state,
                code=exc.code,
                error=str(exc),
            )
            stopped_in = read_state(entity_id)
            if stopped_in != visited[-1]:
                visited.append(stopped_in)
            return Walk(entity_id, started, stopped_in, tuple(visited), str(exc))

        state = read_state(entity_id)
        if state in visited:
            # Not an error state, but not progress either: something moved the
            # entity back where it had already been, and running the same step
            # again would do it for ever.
            logger.warning(
                "pipeline.cycle_detected",
                entity_type=entity_type,
                entity_id=str(entity_id),
                state=state,
                visited=visited,
            )
            break
        visited.append(state)
    else:
        logger.warning(
            "pipeline.step_limit_reached",
            entity_type=entity_type,
            entity_id=str(entity_id),
            state=state,
        )

    return Walk(entity_id, started, state, tuple(visited))


# =============================================================================
# The content pipeline
#
# The same walk over the asset machine. Shorter, and with no equivalent of the
# risk gate's refusal: every step here can be answered from what CROS already
# has, which is why M3 could ship while questions 2 and 4 are still open.
#
# States absent from the table are the stopping points:
#
#   INDEXED   M4's work. The asset is a queue of spans and nothing here cuts.
#   FAILED    terminal. The media could not be fetched, stored or transcribed.
#   PURGED    terminal. The bytes are gone.
# =============================================================================

ASSET_STEPS: Final[Mapping[str, Callable[[uuid.UUID], dict[str, Any]]]] = {
    AssetState.REGISTERED: ingest_asset_guarded,
    AssetState.STORED: transcribe_asset_guarded,
    AssetState.TRANSCRIBED: detect_moments_guarded,
    # **The step that was missing, and its absence is why nothing made clips.**
    # The three pipelines never touched: a campaign stopped at RECOMMENDED for
    # a human, an asset stopped here, and the clip pipeline began at
    # MOMENT_DETECTED - a state only a typed command could produce. So every
    # automatic step after it was unreachable.
    #
    # Unlike the three above it, this one leaves the asset where it is: there
    # is no state for "indexed and cut", so it guards against cutting twice by
    # refusing when a clip already exists rather than by moving on. A sweeper
    # therefore calls it again on later ticks and is answered "already cut",
    # which its own attempt budget stops after a few.
    AssetState.INDEXED: cut_asset_guarded,
}

#: The asset pipeline is four steps. Anything past this is a cycle.
MAX_ASSET_STEPS: Final[int] = 8


# =============================================================================
# The clip pipeline
#
# Two steps, and then a person. States absent from the table are where a clip
# waits for something no machine here does:
#
#   QC_PENDING              only reachable inside qc_clip, which leaves it in
#                           the same call. A clip found here is one whose check
#                           crashed midway, and re-driving it would re-check a
#                           file nothing has changed - so it stops for a human.
#   VIDEO_REVIEW_REQUIRED   M5's reviewer. A machine cannot watch a video.
#   QC_FAILED               terminal. A new clip, not this one (SPEC 25).
#   HUMAN_APPROVED onwards  M6's work.
# =============================================================================

CLIP_STEPS: Final[Mapping[str, Callable[[uuid.UUID], dict[str, Any]]]] = {
    ClipState.MOMENT_DETECTED: generate_clip_guarded,
    ClipState.CLIP_GENERATED: qc_clip_guarded,
}

#: Two steps. Anything past this is a cycle.
MAX_CLIP_STEPS: Final[int] = 4


def advance_clip(clip_id: uuid.UUID, *, max_steps: int = MAX_CLIP_STEPS) -> Walk:
    """Run steps until the clip reaches one nothing handles.

    Which, for a clip, is almost immediately: ``VIDEO_REVIEW_REQUIRED`` is a
    state only a person leaves, and ``QC_FAILED`` is terminal. The walk exists
    for the two machine steps between a moment and that decision, and stops at
    the door of the human exactly as the campaign walk stops at
    ``RECOMMENDED``.
    """
    return _walk(
        clip_id,
        steps=CLIP_STEPS,
        read_state=clip_state,
        entity_type="clip",
        max_steps=max_steps,
    )


def clip_stops_at(state: str) -> bool:
    """True when nothing in the pipeline advances a clip in ``state``."""
    return state not in CLIP_STEPS


def clip_state(clip_id: uuid.UUID) -> str:
    with session_scope() as session:
        clip = session.get(Clip, clip_id)
        if clip is None:
            raise CrosError("clip not found", entity_type="clip", entity_id=str(clip_id))
        return str(clip.state)


def advance_asset(asset_id: uuid.UUID, *, max_steps: int = MAX_ASSET_STEPS) -> Walk:
    """Run steps until the asset reaches one nothing handles.

    ``DOWNLOADING`` is deliberately not a step. An asset found there is one
    whose ingestion crashed between the two transitions, and re-driving it would
    download again on top of a partial upload. It stops, visibly, for a human -
    the same reason the campaign walk refuses to retry a gate that just refused.
    """
    return _walk(
        asset_id,
        steps=ASSET_STEPS,
        read_state=asset_state,
        entity_type="asset",
        max_steps=max_steps,
    )


def asset_stops_at(state: str) -> bool:
    """True when nothing in the pipeline advances an asset in ``state``."""
    return state not in ASSET_STEPS


def asset_state(asset_id: uuid.UUID) -> str:
    with session_scope() as session:
        asset = session.get(Asset, asset_id)
        if asset is None:
            raise CrosError("asset not found", entity_type="asset", entity_id=str(asset_id))
        return str(asset.state)


def _score_then_honour(campaign_id: uuid.UUID) -> dict[str, Any]:
    from cros.infrastructure.workers.production_tasks import honour_operator_approval

    result = score_campaign_guarded(campaign_id)
    honour_operator_approval(campaign_id)
    return result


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
    result = risk_review_campaign_guarded(
        campaign_id, _assessable_types(campaign_id), risk_context_for(campaign_id)
    )
    # The ethical and legal gates are behind it now. If a person pressed
    # Approve, the clips start here whatever this gate said about posting
    # (operator, 2026-11-30) - see ``production_tasks``.
    from cros.infrastructure.workers.production_tasks import produce_if_approved

    try:
        produce_if_approved(campaign_id)
    except Exception as exc:  # the verdict is committed; never fail the walk on this
        logger.error(
            "pipeline.produce_after_risk_failed", campaign_id=str(campaign_id), error=str(exc)
        )
    return result


def risk_context_for(campaign_id: uuid.UUID) -> RiskContext:
    """The declared capability, plus the two facts that belong to *this* campaign.

    ``publish_mode`` stays process-wide and correctly so: which publisher
    adapters are wired is a property of the running system, not of a brief.
    The other two are not, and until this they were defaults for every campaign
    - ``target_platforms`` empty and ``quarantined_accounts`` zero - so two real
    factors could never be raised. Neither can talk a level *down*, so the old
    failure was silence rather than a wrong verdict; this replaces the silence
    with a read of the accounts table, which is where both answers were sitting.

    Channels that may not be published as are left out of both numbers. A
    channel at ``UNKNOWN`` health is not somewhere this campaign would be posted
    (SPEC 29, SPEC 49), so counting its platform as a target would raise
    "outside the brief" about a channel nothing would have used.
    """
    assert _publishing is not None  # the caller checked; narrowing for the type
    with session_scope() as session:
        rows = account_store.all(session)
        row = campaign_rules_store.current(session, campaign_id)
        allowed = (
            () if row is None else campaign_rules_store.spec_of(row).publication.allowed_platforms
        )

    available = tuple(
        dict.fromkeys(row.platform for row in rows if AccountHealth(row.health).allows_publication)
    )
    targets = resolve_targets(available, tuple(allowed))
    quarantined = sum(
        1
        for row in rows
        if row.platform in targets and AccountHealth(row.health) is AccountHealth.QUARANTINE
    )

    return RiskContext(
        publish_mode=_publishing.publish_mode,
        target_platforms=targets,
        quarantined_accounts=quarantined,
        # Deliberately not carried over from the declared context: the
        # observation count is per campaign and per platform, and the economic
        # engine computes it from real history (M7). A number invented here
        # would raise confidence in an assessment nothing had observed.
        observation_count=_publishing.observation_count,
    )


def _assessable_types(campaign_id: uuid.UUID) -> tuple[ContentType, ...]:
    """The content types the risk gate should assess.

    The right input is the set the legal gate cleared, and the risk gate runs
    immediately after it, so on the nominal path the clearance is on the row by
    the time this is read. Against a spec the gate has not run on the clearance
    is unknown, and the brief's own list is the fallback - which errs the safe
    way, since assessing more types can only raise a risk level, never lower
    one.

    An empty tuple is passed through rather than expanded to "all of them",
    whichever list it came from - the gates read it as "nothing type-specific
    to check", which is what both an unstated list and an empty clearance mean
    to a gate that assesses types one at a time.
    """
    with session_scope() as session:
        row = campaign_rules_store.current(session, campaign_id)
        if row is None:
            return ()
        cleared = campaign_rules_store.cleared_types_of(row)
        if cleared is not None:
            return cleared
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
        "campaign_id": str(walk.entity_id),
        "started_in": walk.started_in,
        "finished_in": walk.finished_in,
        "visited": list(walk.visited),
        "error": walk.error,
    }


@celery_app.task(name="cros.critical.advance_asset")
def advance_asset_task(asset_id: str) -> dict[str, Any]:
    """Carry an asset from wherever it is as far as it can go.

    Each step is guarded by the kill switch on its own, so this adds no guard:
    a switch thrown mid-walk stops the next step and the walk reports where the
    asset got to.
    """
    walk = advance_asset(uuid.UUID(asset_id))
    return {
        "asset_id": str(walk.entity_id),
        "started_in": walk.started_in,
        "finished_in": walk.finished_in,
        "visited": list(walk.visited),
        "error": walk.error,
    }
