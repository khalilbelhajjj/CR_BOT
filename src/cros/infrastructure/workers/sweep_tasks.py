"""The scheduled sweep (Known gaps #2), and everything it refuses to do.

Until now nothing in CROS moved except because a human asked. That was a
property rather than an accident, written into the README, and reopening it was
a decision the operator took on 2026-08-25: a brief that arrives should be
carried as far as the first *decision* without being asked twice.

What it carries is deliberately narrow, and the narrowness is enforced in three
places rather than described in one:

* :mod:`cros.core.services.sweeper` decides *whether* an entity qualifies, and
  reads the pipeline's own ``STEPS`` tables to do it. Every state absent from
  those tables is a stopping point with a reason, and a sweeper that invented
  its own list of safe states would be a second opinion that drifts.
* The walkers it calls are the same ones a button calls. There is no sweeper
  copy of any gate, any transition or any refusal.
* The kill switch is respected by the walkers themselves, because every step in
  those tables is already a guarded task. A sweep during a halt advances
  nothing and says so per entity.

*Which* of the qualifying entities a tick spends its batch on is a fourth
question, and it is answered in the same borrowed way: this module reads each
candidate's campaign score and the pure sweeper orders by
``cros.core.economics.ranking``. A sweeper with its own idea of which campaign
is worth working on would be a second opinion about the only thing CROS is for.

What it will never do, whatever it finds:

* **decide anything.** No verdict, no approval, no rejection. It only re-enters
  work a machine owes.
* **retry a gate that refused.** A refusal moves the entity to a state the
  ``STEPS`` table does not contain, so the sweeper cannot see it again.
* **retry the same entity for ever.** A *failure* leaves the state where it was,
  which is the one case that would otherwise repeat until the bill arrives, so
  attempts are counted in the audit log and run out.
* **spend an attempt without saying what happened to it.** Added 2026-08-27,
  after seven real assets accumulated twenty-one attempts between them and a
  history that explained none of them. A sweep that moves nothing writes a
  ``SWEEP_STALLED`` row carrying what stopped it, and the refusal on the next
  tick repeats it: "already swept 3 times without moving - last time: no
  transcription client is configured" is an answer, where the count alone is
  only the question.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.config import Settings, get_settings
from cros.core.domain.enums import PayoutState
from cros.core.domain.events import Actor, EntityType, EventType
from cros.core.economics.models import CampaignScore as Score
from cros.core.logging import get_logger
from cros.core.ports.usage import Money
from cros.core.services.sweep_report import SweepTally, SweepWorkReport, build
from cros.core.services.sweeper import SweepCandidate, SweepDecision, SweepPolicy, decide
from cros.infrastructure.postgres.audit import audit_log
from cros.infrastructure.postgres.models import Asset, Campaign, Clip, Event, Payout
from cros.infrastructure.postgres.scores import score_store
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.workers.celery_app import celery_app
from cros.infrastructure.workers.pipeline import (
    ASSET_STEPS,
    CLIP_STEPS,
    INTAKE_STEPS,
    STEPS,
    Walk,
    advance,
    advance_asset,
    advance_clip,
    advance_intake,
)

logger = get_logger(__name__)

_SWEEPER = Actor.system("sweeper")


def kinds_from(settings: Settings) -> tuple[_Kind, ...]:
    """The machines this deployment lets the sweeper walk.

    An unknown name is logged and dropped rather than refused: a worker that
    will not start because of a typo in a comma-separated list is worse than
    one that sweeps less than intended.

    **A list that names nothing known sweeps nothing**, which is the direction
    that matters. Falling back to all three would mean a typo silently
    resuming the campaign walker - the one that calls a billed model - which is
    the opposite of what anybody typing this setting is trying to do. Only an
    *empty* setting means "all", because that is somebody declining to choose
    rather than choosing wrongly.

    And whatever the list says, **campaigns are dropped when the configured
    model bills**. The setting is what an operator wanted; the provider is what
    a tick would actually cost, and only the second one is still true after
    somebody edits ``.env`` months later.
    """
    wanted = {part.strip().lower() for part in settings.sweeper_kinds.split(",") if part.strip()}
    # Not a name anybody chooses: it follows ``campaign`` below, and only if
    # campaigns survive the cost rule.
    wanted.discard("intake")
    if not wanted:
        wanted = {kind.name for kind in KINDS if kind.name != "intake"}
    else:
        unknown = wanted - {kind.name for kind in KINDS}
        if unknown:
            logger.warning(
                "sweeper.unknown_kinds", named=sorted(unknown), known=[kind.name for kind in KINDS]
            )

    # **The campaign walker is allowed to run by itself only while an answer is
    # free.** Its steps go through the parser and the ethical gate, and both
    # call a model; on 2026-09-08 a timer doing exactly this burned 1.80 USD in
    # an hour, and the fix then was to leave ``campaign`` out of the setting and
    # remember why. A memory is the wrong guard - it holds until the day
    # somebody points ``llm_provider`` back at a hosted API, which changes the
    # cost of every tick and nothing in this list.
    #
    # So the fact decides instead. A local model is free to call, so the whole
    # pipeline runs unattended on it; a billed one drops campaigns from the tick
    # here, whatever the setting says, and the campaign waits for a person to
    # ask - which is where CROS started.
    if "campaign" in wanted and not settings.model_is_local():
        logger.warning(
            "sweeper.campaigns_not_swept",
            provider=settings.llm_provider,
            remediation=(
                "the campaign gates call a model that bills, so a timer may not "
                "walk them; run a local model (CROS_LLM_PROVIDER=ollama) to sweep "
                "campaigns unattended, or advance them from /board or the CLI"
            ),
        )
        wanted.discard("campaign")

    # **Intake rides with campaigns** rather than being a name to remember in
    # ``.env``: it is the front of the same walk, and a deployment that sweeps
    # campaigns and forgot to add "intake" would be back to new campaigns
    # waiting days behind the gate. Its big batch is for the rules parser only:
    # a parse that calls a model is as slow as a gate, and takes the batch the
    # policy sets like everything else.
    if "campaign" in wanted:
        wanted.add("intake")
    chosen = tuple(kind for kind in KINDS if kind.name in wanted)
    if settings.parse_strategy() != "rules":
        chosen = tuple(replace(kind, batch_size=None) for kind in chosen)
    return chosen


@dataclass(frozen=True, slots=True)
class _Kind:
    """One entity type the sweeper knows how to pick up and re-drive."""

    name: str
    entity_type: EntityType
    model: type[Campaign] | type[Clip] | type[Asset]
    steps: Mapping[str, Any]
    walk: Callable[[uuid.UUID], Walk]
    #: The column holding the campaign whose score ranks this kind of work. A
    #: campaign is its own; a clip and an asset carry a nullable foreign key,
    #: and the null is real - footage can be ingested before anybody decides
    #: which campaign it is for. Those rank as unscored, which is where the
    #: unknown belongs and is not last.
    campaign_column: Any
    #: How many to walk per tick, when it is not the policy's. Only ``intake``
    #: sets one: its steps are milliseconds, the policy's batch is sized for
    #: ten-minute gate walks.
    batch_size: int | None = None


#: The three machines that have a walker. Posts are deliberately absent: every
#: state a post can be stuck in is one where a human owes an answer - a URL, a
#: view count, a "could not post it" - and there is no machine step to re-run.
KINDS: tuple[_Kind, ...] = (
    # First, so a tick reads what was just discovered before it spends ten
    # minutes on a gate. See ``pipeline.INTAKE_STEPS``.
    _Kind(
        "intake",
        EntityType.CAMPAIGN,
        Campaign,
        INTAKE_STEPS,
        advance_intake,
        Campaign.id,
        batch_size=25,
    ),
    _Kind("campaign", EntityType.CAMPAIGN, Campaign, STEPS, advance, Campaign.id),
    _Kind("clip", EntityType.CLIP, Clip, CLIP_STEPS, advance_clip, Clip.campaign_id),
    _Kind("asset", EntityType.ASSET, Asset, ASSET_STEPS, advance_asset, Asset.campaign_id),
)


@dataclass(frozen=True, slots=True)
class SweepReport:
    """What one tick did, per kind and in total."""

    swept: int = 0
    moved: int = 0
    failed: int = 0
    skipped: int = 0

    def plus(self, other: SweepReport) -> SweepReport:
        return SweepReport(
            swept=self.swept + other.swept,
            moved=self.moved + other.moved,
            failed=self.failed + other.failed,
            skipped=self.skipped + other.skipped,
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "swept": self.swept,
            "moved": self.moved,
            "failed": self.failed,
            "skipped": self.skipped,
        }


def sweep(
    *,
    settings: Settings | None = None,
    clock: Clock | None = None,
    kinds: Sequence[_Kind] | None = None,
) -> dict[str, Any]:
    """One tick. Returns what it did, per kind.

    Disabled is not an error and not a silence: it returns a report saying so,
    because a sweeper that answers nothing is indistinguishable from a beat
    schedule that never fired.
    """
    settings = settings or get_settings()
    if not settings.sweeper_enabled:
        logger.info("sweeper.disabled")
        return {"enabled": False, "totals": SweepReport().as_dict()}

    clock = clock or SystemClock()
    policy = SweepPolicy(
        stale_after=timedelta(minutes=settings.sweeper_stale_after_minutes),
        max_attempts=settings.sweeper_max_attempts,
        batch_size=settings.sweeper_batch_size,
    )
    window = timedelta(hours=settings.sweeper_attempt_window_hours)

    # An explicit argument wins - a caller asking for one kind means it - and
    # otherwise the setting decides. See ``Settings.sweeper_kinds``: walking
    # campaigns spends money and walking assets and clips does not, and until
    # this existed one switch governed both.
    per_kind: dict[str, dict[str, int]] = {}
    totals = SweepReport()
    for kind in kinds or kinds_from(settings):
        report = _sweep_kind(kind, policy=policy, window=window, clock=clock)
        per_kind[kind.name] = report.as_dict()
        totals = totals.plus(report)

    logger.info("sweeper.tick", **totals.as_dict())
    return {"enabled": True, "totals": totals.as_dict(), "kinds": per_kind}


def plan(
    *,
    settings: Settings | None = None,
    clock: Clock | None = None,
    kinds: Sequence[_Kind] | None = None,
) -> dict[str, tuple[SweepDecision, ...]]:
    """What a tick would do, deciding everything and touching nothing.

    Honest as a preview because the decision is pure: the same candidates
    through the same function produce the same answers a real tick would act
    on. The one thing it cannot promise is the passage of time - an entity one
    minute short of the grace period here is swept by the tick after next.

    ``sweeper_enabled`` is deliberately ignored. Being able to see what a
    sweeper *would* do is the main reason to look before turning one on.
    """
    settings = settings or get_settings()
    clock = clock or SystemClock()
    policy = SweepPolicy(
        stale_after=timedelta(minutes=settings.sweeper_stale_after_minutes),
        max_attempts=settings.sweeper_max_attempts,
        batch_size=settings.sweeper_batch_size,
    )
    window = timedelta(hours=settings.sweeper_attempt_window_hours)
    now = clock.now()

    planned: dict[str, tuple[SweepDecision, ...]] = {}
    for kind in kinds or KINDS:
        with session_scope() as session:
            candidates = _candidates(session, kind, policy=policy, window=window, now=now)
        planned[kind.name] = decide(candidates, steps=kind.steps, policy=policy, now=now)
    return planned


def work_done(
    *,
    days: int = 7,
    settings: Settings | None = None,
    clock: Clock | None = None,
) -> SweepWorkReport:
    """What the sweeper has actually spent its ticks on, per campaign.

    Phase 8's first half. The order the sweeper works in is a *claim* - "this
    campaign is the best use of the next hour" - and until this existed nothing
    checked it against anything at all. Reading it back is what turns the
    ranking from an opinion the score prints into something that can be wrong.

    Read from the audit log rather than from a counter, for the reason the
    budget is: the log is append-only and cannot be quietly reset, and "the
    machine picked this up at 04:10" is exactly the kind of fact it exists to
    hold. ``sweeper_enabled`` is irrelevant here - the history of a sweeper
    somebody has since turned off is still its history.
    """
    settings = settings or get_settings()
    clock = clock or SystemClock()
    since = clock.now() - timedelta(days=days)

    with session_scope() as session:
        tallies = _tallies_since(session, since)
        campaign_ids = [t.campaign_id for t in tallies if t.campaign_id is not None]
        unique = list(dict.fromkeys(campaign_ids))
        return build(
            tallies,
            days=days,
            titles=_titles(session, unique),
            scores=_worth_of(session, unique),
            earned=_earned(session, unique),
        )


def _tallies_since(session: Session, since: datetime) -> list[SweepTally]:
    """Per-entity attempt and stall counts, with each entity's campaign.

    One pass per kind rather than one query: the campaign an entity belongs to
    lives in a different column of a different table for each of them, and a
    union that pretended otherwise would need three CASE expressions to say the
    same thing less clearly.
    """
    tallies: list[SweepTally] = []
    # One pass per *entity type*: ``intake`` and ``campaign`` walk the same
    # table, and two passes over it would count every campaign twice.
    for kind in {kind.entity_type: kind for kind in KINDS}.values():
        rows = session.execute(
            select(Event.entity_id, Event.event_type, func.count())
            .where(
                Event.event_type.in_(
                    [EventType.SWEEP_ATTEMPTED.value, EventType.SWEEP_STALLED.value]
                ),
                Event.entity_type == kind.entity_type.value,
                Event.occurred_at >= since,
            )
            .group_by(Event.entity_id, Event.event_type)
        )

        counts: dict[uuid.UUID, dict[str, int]] = {}
        for entity_id, event_type, count in rows:
            if entity_id is None:
                continue
            counts.setdefault(entity_id, {})[str(event_type)] = int(count)
        if not counts:
            continue

        campaigns = _campaign_of(session, kind, list(counts))
        stalls = _last_stalls(session, kind.entity_type, list(counts), since=since)
        tallies.extend(
            SweepTally(
                entity_id=entity_id,
                entity_type=kind.name,
                campaign_id=campaigns.get(entity_id),
                attempts=per.get(EventType.SWEEP_ATTEMPTED.value, 0),
                stalls=per.get(EventType.SWEEP_STALLED.value, 0),
                last_stall=stalls.get(entity_id),
            )
            for entity_id, per in counts.items()
        )
    return tallies


def _campaign_of(
    session: Session, kind: _Kind, entity_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, uuid.UUID | None]:
    rows = session.execute(
        select(kind.model.id, kind.campaign_column).where(kind.model.id.in_(list(entity_ids)))
    )
    return dict(rows.all())


def _titles(session: Session, campaign_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not campaign_ids:
        return {}
    rows = session.execute(
        select(Campaign.id, Campaign.title).where(Campaign.id.in_(list(campaign_ids)))
    )
    return {campaign_id: title or "untitled" for campaign_id, title in rows}


def _earned(session: Session, campaign_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Money]:
    """What has actually been received, per campaign.

    ``RECEIVED`` only. An ``EXPECTED`` payout is what the brief's terms owe,
    which is a different number with a different meaning, and adding the two
    would produce a figure that is neither. A campaign with no payout rows is
    simply absent - it has not earned zero, nobody has measured it.
    """
    if not campaign_ids:
        return {}
    rows = session.execute(
        select(Payout.campaign_id, Payout.currency, func.sum(Payout.amount))
        .where(
            Payout.campaign_id.in_(list(campaign_ids)),
            Payout.state == PayoutState.RECEIVED.value,
        )
        .group_by(Payout.campaign_id, Payout.currency)
    )
    return {
        campaign_id: Money(amount, currency)
        for campaign_id, currency, amount in rows
        if amount is not None
    }


def _sweep_kind(
    kind: _Kind, *, policy: SweepPolicy, window: timedelta, clock: Clock
) -> SweepReport:
    now = clock.now()
    if kind.batch_size is not None:
        policy = replace(policy, batch_size=kind.batch_size)
    with session_scope() as session:
        candidates = _candidates(session, kind, policy=policy, window=window, now=now)

    decisions = decide(candidates, steps=kind.steps, policy=policy, now=now)
    report = SweepReport()

    for decision in decisions:
        if not decision.sweep:
            _log_skip(kind, decision)
            report = report.plus(SweepReport(skipped=1))
            continue
        report = report.plus(_run_one(kind, decision.candidate, now=now))
    return report


def _candidates(
    session: Session,
    kind: _Kind,
    *,
    policy: SweepPolicy,
    window: timedelta,
    now: datetime,
) -> list[SweepCandidate]:
    """Everything in a machine state, oldest first, with its attempt count.

    The state filter is applied in SQL and the rest in
    :func:`~cros.core.services.sweeper.decide`, which is the split that keeps
    the interesting decisions testable without a database - but it means the
    query has to ask for the *same* states the pure decision will accept, so
    both read ``kind.steps``.

    Oldest first is what SQL still decides, and it is no longer the final word:
    :func:`~cros.core.services.sweeper.decide` reorders by what each entity's
    campaign is worth. The two live together because the sort is stable, so age
    breaks ties inside a tier - and because the limit here is a *window*, not
    the batch. It is the oldest four batches' worth, and the ranking chooses
    within it. A backlog deeper than that is one where the sweeper is looking at
    the oldest 100 rather than at everything, which is a bounded and honest
    thing for a tick to do; making it unbounded would mean scoring the whole
    table every ten minutes to order 25 pieces of work.
    """
    rows = session.execute(
        select(
            kind.model.id,
            kind.model.state,
            kind.model.state_changed_at,
            kind.campaign_column,
        )
        .where(kind.model.state.in_(list(kind.steps)))
        .order_by(kind.model.state_changed_at.asc().nullsfirst())
        .limit(policy.batch_size * 4)
    ).all()
    if not rows:
        return []

    attempts = _attempts_since(
        session,
        kind.entity_type,
        [row[0] for row in rows],
        since=now - window,
    )
    worth = _worth_of(session, [row[3] for row in rows if row[3] is not None])
    stalls = _last_stalls(session, kind.entity_type, [row[0] for row in rows], since=now - window)
    return [
        SweepCandidate(
            entity_id=row[0],
            state=str(row[1]),
            state_changed_at=row[2],
            attempts=attempts.get(row[0], 0),
            worth=worth.get(row[3]),
            last_stall=stalls.get(row[0]),
        )
        for row in rows
    ]


def _last_stalls(
    session: Session,
    entity_type: EntityType,
    entity_ids: Sequence[uuid.UUID],
    *,
    since: datetime,
) -> dict[uuid.UUID, str]:
    """What each entity said the last time a sweep achieved nothing.

    Read over the same window the budget is counted over, because it exists to
    complete the same sentence: "already swept three times without moving" is
    the count, and this is the reason. Anything older belongs to a different
    configuration of the machine and would explain the wrong failure.
    """
    if not entity_ids:
        return {}
    rows = session.execute(
        select(Event.entity_id, Event.reason)
        .where(
            Event.event_type == EventType.SWEEP_STALLED.value,
            Event.entity_type == entity_type.value,
            Event.entity_id.in_(list(entity_ids)),
            Event.occurred_at >= since,
        )
        .ext(distinct_on(Event.entity_id))
        .order_by(Event.entity_id, Event.occurred_at.desc())
    ).all()
    return {entity_id: reason for entity_id, reason in rows if entity_id is not None and reason}


def _worth_of(session: Session, campaign_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Score]:
    """The current score of every campaign in the batch, as a domain object.

    Through :meth:`~cros.infrastructure.postgres.scores.ScoreStore.score_of`
    rather than off the columns, for the reason that method gives: the ranking
    is ``cros.core.economics``'s and a second reader working off the ORM row is
    how two notions of "best" come to exist.
    """
    rows = score_store.current_many(session, list(dict.fromkeys(campaign_ids)))
    return {campaign_id: score_store.score_of(row) for campaign_id, row in rows.items()}


def _attempts_since(
    session: Session,
    entity_type: EntityType,
    entity_ids: Sequence[uuid.UUID],
    *,
    since: datetime,
) -> dict[uuid.UUID, int]:
    """How many times each entity has been swept inside the window.

    Counted from the audit log rather than from a column, for two reasons. The
    log is append-only and already indexed on ``(entity_type, entity_id)``, so
    the budget cannot be quietly reset by anything short of forging history;
    and a sweep attempt is exactly the kind of fact the log exists to hold -
    "the machine picked this up by itself at 04:10" is something an operator
    reading a bill needs to be able to find.
    """
    rows = session.execute(
        select(Event.entity_id, func.count())
        .where(
            Event.event_type == EventType.SWEEP_ATTEMPTED.value,
            Event.entity_type == entity_type.value,
            Event.entity_id.in_(list(entity_ids)),
            Event.occurred_at >= since,
        )
        .group_by(Event.entity_id)
    )
    return {entity_id: int(count) for entity_id, count in rows if entity_id is not None}


def _run_one(kind: _Kind, candidate: SweepCandidate, *, now: datetime) -> SweepReport:
    """Record the attempt, then make it.

    In that order, and it matters. If the walk crashes the process, the attempt
    is already on file - so a step that kills its worker every time is spent out
    of budget rather than retried until somebody notices. The opposite order
    optimises for a tidier log and pays for it with an infinite loop.
    """
    with session_scope() as session:
        audit_log.record(
            session,
            event_type=EventType.SWEEP_ATTEMPTED,
            entity_type=kind.entity_type,
            entity_id=candidate.entity_id,
            actor=_SWEEPER,
            reason=f"Stuck in {candidate.state}; re-entering the pipeline unasked.",
            input_={"state": candidate.state, "attempt": candidate.attempts + 1},
            # The sweeper's own instant, not the audit log's. The budget is
            # counted from these rows against the same clock that decides
            # staleness, and two clocks would make the window mean one thing
            # when it is written and another when it is read.
            occurred_at=now,
        )

    try:
        walk = kind.walk(candidate.entity_id)
    except Exception as exc:  # pragma: no cover - a walker that raises is a bug
        # The walkers carry their errors on the result rather than raising, so
        # this is the unexpected path. It must not take the tick down with it:
        # one poisoned entity would stop every other entity being swept.
        logger.error(
            "sweeper.walk_raised",
            kind=kind.name,
            entity_id=str(candidate.entity_id),
            error=str(exc),
        )
        _record_stall(kind, candidate, f"the walker raised: {exc}", now=now)
        return SweepReport(swept=1, failed=1)

    logger.info(
        "sweeper.swept",
        kind=kind.name,
        entity_id=str(candidate.entity_id),
        path=walk.summary(),
        moved=walk.moved,
    )
    if not walk.moved:
        _record_stall(kind, candidate, walk.summary(), now=now)
    return SweepReport(swept=1, moved=int(walk.moved), failed=int(walk.error is not None))


def _record_stall(kind: _Kind, candidate: SweepCandidate, detail: str, *, now: datetime) -> None:
    """Write down that the sweep achieved nothing, and what stopped it.

    **Found in production.** Seven assets carried three ``SWEEP_ATTEMPTED`` rows
    each and not one word about the refusal that met them - the worker had no
    transcriber, and the entity's own history could not have told anybody that.
    An attempt with no outcome beside it is half a record, and it is the half
    that does not help.

    Only the stalls. A sweep that *moved* something has already written the
    transitions that say so, and a second row repeating them would be noise in
    an append-only table. This is deliberately not counted against the budget
    either: ``SWEEP_ATTEMPTED`` is the budget, and counting an outcome as a
    second attempt would halve it.
    """
    with session_scope() as session:
        audit_log.record(
            session,
            event_type=EventType.SWEEP_STALLED,
            entity_type=kind.entity_type,
            entity_id=candidate.entity_id,
            actor=_SWEEPER,
            reason=f"Swept and did not move: {detail}",
            input_={"state": candidate.state, "attempt": candidate.attempts + 1},
            occurred_at=now,
        )


def _log_skip(kind: _Kind, decision: SweepDecision) -> None:
    logger.info(
        "sweeper.skipped",
        kind=kind.name,
        entity_id=str(decision.candidate.entity_id),
        state=decision.candidate.state,
        reason=decision.reason,
    )


#: The sweep's own time limits, above the app-wide pair (30/35 minutes).
#:
#: Those defaults say "a task running this long is stuck rather than slow",
#: which is true of a render and false of this one: a tick walks a whole
#: campaign, and against a local 8B on CPU that is nineteen model calls - five
#: to parse the brief, thirteen policy categories and a catch-all to review it
#: - at roughly a minute each. Measured at 20-30 minutes per campaign on this
#: machine, which sits close enough to the 30-minute soft limit that the
#: default would kill perfectly healthy ticks partway through a gate.
#:
#: Still bounded, and bounded per *campaign* rather than per tick, because
#: ``sweeper_batch_size`` is what decides how many a tick walks. Raised here
#: rather than app-wide so a media task that hangs is still cut at 30 minutes.
_SWEEP_SOFT_LIMIT_SECONDS: Final[int] = 3600
_SWEEP_HARD_LIMIT_SECONDS: Final[int] = 3900


@celery_app.task(
    name="cros.default.sweep",
    soft_time_limit=_SWEEP_SOFT_LIMIT_SECONDS,
    time_limit=_SWEEP_HARD_LIMIT_SECONDS,
)
def sweep_task() -> dict[str, Any]:
    return sweep()
