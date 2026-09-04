"""The operator's way in (SPEC 4, SPEC 31, SPEC 49).

Everything a human may do to CROS goes through this class. Telegram is one
transport in front of it; the CLI is another. Neither of them decides anything,
which is the point: a transport that could decide would be a second place where
the rules live.

The order of a press is the whole design, and each step is where it is for a
reason:

1. **Authorise.** An unlisted user id is refused and audited before anything is
   read. An empty allowlist authorises nobody (SPEC 49) - an unconfigured
   control plane is closed, not open.
2. **Check the kill switch**, but only for actions that move a campaign
   *forward*. See :meth:`_ensure_allowed`.
3. **Consume the token.** One atomic claim. A double press loses here.
4. **Transition**, passing the state the button was rendered against as
   ``expected_from``. A campaign that moved on refuses the press and the
   refusal is recorded rather than raised past the commit - the token is spent
   either way, because a stale button must not become pressable again by
   failing.
5. **Commit**, then talk to the network. Stripping the old keyboard and
   dispatching the pipeline both happen after the transaction, so no HTTP call
   is ever made with a row lock held.

Nothing here approves anything on its own, and there is no path from
``REVIEW_REQUIRED`` to an approval: the vocabulary in ``cros.core.control``
offers no such action and the state machine would refuse it if it did.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cros.campaign.eligibility import fails_brief
from cros.control.dispatch import (
    BriefIntake,
    ClipDecider,
    Dispatcher,
    EthicalReleaser,
    MediaIntake,
    NullDispatcher,
    PostRecorder,
    RefusingBriefIntake,
    RefusingClipDecider,
    RefusingEthicalReleaser,
    RefusingMediaIntake,
    RefusingPostRecorder,
)
from cros.control.render import (
    answered_line,
    applied_line,
    campaign_card,
    clip_card,
    post_card,
    prepared_lines,
    publish_choice_card,
    refusal_line,
    rejected_answer_line,
    unparsed_clause_messages,
)
from cros.control.views import (
    AccountView,
    CampaignView,
    ChannelChoice,
    ClipView,
    PostView,
    SourcesView,
    StatusView,
    edit_notes_of,
)
from cros.core.attention import Bucket, Waiting
from cros.core.clock import Clock, SystemClock, ensure_utc
from cros.core.control import (
    CAMPAIGN_ENTITY,
    CLIP_ENTITY,
    POST_ENTITY,
    ActionSpec,
    ControlAction,
    PromptSpec,
    actions_for,
    parse_reply,
    prompt_for,
    prompts_for,
    spec_for,
)
from cros.core.domain.enums import (
    AccountHealth,
    CampaignState,
    ClipState,
    PostState,
    Remedy,
)
from cros.core.domain.events import Actor, EntityType, EventType
from cros.core.domain.rules_spec import RulesSpec
from cros.core.errors import (
    ActionStateMismatchError,
    CrosError,
    StateMachineError,
    UnauthorisedError,
)
from cros.core.logging import get_logger
from cros.core.ports.notification import (
    ActionButton,
    DeliveredMessage,
    NotificationProvider,
    OutboundMessage,
)
from cros.core.ports.storage import StorageProvider
from cros.core.services.kill_switch import KillSwitchState
from cros.core.services.sweep_report import SweepWorkReport
from cros.infrastructure.postgres.accounts import (
    TESTABLE_FIELDS,
    account_kpi,
    account_store,
)
from cros.infrastructure.postgres.actions import (
    ActionStore,
    ConsumedAction,
    action_store,
)
from cros.infrastructure.postgres.audit import AuditLog, audit_log
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.clips import clip_store
from cros.infrastructure.postgres.consent import consent_store
from cros.infrastructure.postgres.kill_switch import PostgresKillSwitch
from cros.infrastructure.postgres.metrics import metric_store
from cros.infrastructure.postgres.models import Account, Campaign, Clip, Metric, Post, Template
from cros.infrastructure.postgres.posts import post_store
from cros.infrastructure.postgres.scores import score_store
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.postgres.transitions import TransitionService, transition_service
from cros.infrastructure.workers.guards import ensure_operations_allowed
from cros.infrastructure.workers.sweep_tasks import work_done

logger = get_logger(__name__)

#: Telegram's own ceiling on a bot upload. A clip above it falls back to the
#: presigned link, which on a private store means the card says it has no
#: video rather than pretending otherwise.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024

#: States in which a campaign is waiting for a person, in the order an operator
#: should work through them: decide first, then act on what you decided, then
#: unblock what is stuck.
AWAITING_HUMAN: tuple[str, ...] = (
    CampaignState.RECOMMENDED,
    CampaignState.MANUAL_JOIN_REQUIRED,
    CampaignState.REVIEW_REQUIRED,
)


@dataclass(frozen=True, slots=True)
class PressOutcome:
    """What a pressed button did.

    ``applied`` false is not an error path in the exceptional sense: a stale
    button is an ordinary event in a system where the same card can sit in
    scrollback for a day. The token is spent, the refusal is audited, and the
    operator gets a sentence explaining what happened.
    """

    action: ControlAction
    #: What was pressed. ``entity_type`` rather than a second field per kind:
    #: campaigns and clips are both decided through this, and a field named
    #: after one of two callers is a field that lies half the time.
    entity_type: str
    entity_id: uuid.UUID
    applied: bool
    from_state: str
    to_state: str | None
    message: str
    #: Where the original card was rendered, when known - so the caller can
    #: strip its keyboard.
    delivered: DeliveredMessage | None = None
    #: The question this press asked, when it asked one instead of moving
    #: something. Asked *after* the transaction commits, exactly as the keyboard
    #: is stripped after it - the token must exist before the message carrying
    #: it is sent, and no HTTP call is made with a row lock held.
    asked: PendingQuestion | None = None
    #: A post to show next, when the press created one. Preparing a clip ends
    #: with a package and two things an operator can say about it, and they
    #: should not have to type a command to get the card that offers them.
    follow_with_post: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class PendingQuestion:
    """A prompt token that exists and has not yet been asked out loud."""

    prompt_id: uuid.UUID
    spec: PromptSpec


@dataclass(frozen=True, slots=True)
class ReplyOutcome:
    """What a typed answer did.

    ``applied`` false covers two different things and ``spent`` is the
    difference: a value that could not be read leaves the question standing, and
    a value that arrived after the entity had moved on does not. Only the second
    costs the operator a card.
    """

    action: ControlAction
    entity_type: str
    entity_id: uuid.UUID
    applied: bool
    spent: bool
    message: str


class ControlPlane:
    """The operator's commands, over campaigns and over the system itself."""

    def __init__(
        self,
        notifier: NotificationProvider,
        *,
        allowed_user_ids: frozenset[int],
        action_ttl: timedelta = timedelta(hours=1),
        clock: Clock | None = None,
        actions: ActionStore | None = None,
        transitions: TransitionService | None = None,
        kill_switch: PostgresKillSwitch | None = None,
        dispatcher: Dispatcher | None = None,
        clip_decider: ClipDecider | None = None,
        post_recorder: PostRecorder | None = None,
        ethical_releaser: EthicalReleaser | None = None,
        brief_intake: BriefIntake | None = None,
        media_intake: MediaIntake | None = None,
        storage: StorageProvider | None = None,
        audit: AuditLog | None = None,
    ) -> None:
        self._notifier = notifier
        self._allowed = allowed_user_ids
        self._ttl = action_ttl
        self._clock = clock or SystemClock()
        self._actions = actions or action_store
        self._transitions = transitions or transition_service
        self._kill_switch = kill_switch or PostgresKillSwitch(clock=self._clock)
        self._dispatcher = dispatcher or NullDispatcher()
        self._clips = clip_decider or RefusingClipDecider()
        self._posts = post_recorder or RefusingPostRecorder()
        #: Inert by default in a way the others are not: it is asked
        #: whether a clearance is offerable *before* any button is drawn,
        #: and the refusing one answers no, so an unwired control plane
        #: shows no clearance button rather than one that raises.
        self._ethics = ethical_releaser or RefusingEthicalReleaser()
        self._intake = brief_intake or RefusingBriefIntake()
        self._media = media_intake or RefusingMediaIntake()
        #: Optional, and its absence is a normal configuration rather than a
        #: fault: without it a clip card carries no video and says so.
        self._storage = storage
        self._audit = audit or audit_log

    # =========================================================================
    # Authorisation
    # =========================================================================

    def authorise(self, user_id: int) -> None:
        """Refuse anyone not on the allowlist, and record the attempt.

        Enforced here rather than only in the transport. A second transport
        added later - a CLI, a web hook, a test harness - inherits the check by
        construction instead of by remembering to write it.
        """
        if user_id in self._allowed:
            return

        with session_scope() as session:
            self._audit.record(
                session,
                event_type=EventType.UNAUTHORISED_ACCESS_ATTEMPT,
                entity_type=EntityType.SYSTEM,
                entity_id=None,
                actor=Actor.human(str(user_id)),
                reason=f"Telegram user {user_id} is not on the allowlist.",
                input_={"user_id": user_id},
                decision={"authorised": False},
            )
        logger.warning("control.unauthorised", user_id=user_id)
        raise UnauthorisedError(
            "Not authorised to use this control plane",
            user_id=str(user_id),
        )

    # =========================================================================
    # Reads
    # =========================================================================

    def now(self) -> datetime:
        """The clock the control plane renders against.

        Exposed so a transport formats a card against the same instant the
        service would, rather than reaching for ``datetime.now()`` and putting
        an untestable clock in the one place a test would want to freeze.
        """
        return self._clock.now()

    def queue(self, *, limit: int = 10) -> list[CampaignView]:
        """Everything waiting on a human, newest scores attached.

        Not ranked here. ``render.queue_summary`` orders it through
        ``cros.core.economics.rank_key``, so the ordering lives in the domain
        and one notion of "best" serves the CLI and the control plane alike.
        """
        with session_scope() as session:
            rows = (
                session.execute(
                    select(Campaign)
                    .where(Campaign.state.in_(AWAITING_HUMAN))
                    .order_by(Campaign.state_changed_at.desc().nullslast())
                    .limit(limit)
                )
                .scalars()
                .all()
            )
            return [self._view(session, row) for row in rows]

    def waiting(self) -> Waiting:
        """Every human gate in the system, counted at one moment.

        Counts, not views, and therefore not the ``queue`` / ``clip_queue``
        methods above: those cap at ``limit`` because a card list has to fit on
        a phone, and a digest that said "10 clips" when there were eighteen
        would understate the backlog with the same number every time.

        One transaction, so the counts describe one instant. Six separate reads
        could produce a digest in which a clip was approved between two of them
        and appears in neither column - arithmetic an operator notices once and
        stops trusting afterwards.
        """
        with session_scope() as session:
            return Waiting(
                campaigns=self._bucket(session, Campaign, Campaign.state.in_(AWAITING_HUMAN)),
                clips=self._bucket(
                    session, Clip, Clip.state == ClipState.VIDEO_REVIEW_REQUIRED.value
                ),
                channels=self._bucket(session, Clip, Clip.state == ClipState.HUMAN_APPROVED.value),
                uploads=self._bucket(session, Post, Post.state == PostState.PENDING.value),
                unreachable=self._unreachable(session),
                unmeasured=self._unmeasured(session),
            )

    def _bucket(self, session: Session, model: Any, condition: Any) -> Bucket:
        """How many are waiting, and since when the oldest has been.

        ``state_changed_at`` rather than ``created_at``: what the operator is
        owed is how long this has been *stuck*, and a clip rendered on Monday
        that only reached review on Friday has been waiting since Friday.
        """
        count, oldest = session.execute(
            select(func.count(), func.min(model.state_changed_at)).where(condition)
        ).one()
        if not count:
            return Bucket()
        # A row whose state predates the column is not "waiting since never".
        # Now is the only honest answer left: it has been waiting no time at
        # all as far as anything on file can show.
        return Bucket(count=int(count), since=ensure_utc(oldest) if oldest else self._clock.now())

    def _unreachable(self, session: Session) -> Bucket:
        """Live posts the platform will show nobody.

        In Python rather than SQL, over the live posts only: the answer is the
        newest reading that *carries* an audience, which is what
        ``latest_visibility`` means, and a query that inlined a different
        version of that rule would be a second opinion on the one question
        phase 9 exists to have exactly one answer to.
        """
        stuck = [
            row
            for row in session.execute(
                select(Post).where(Post.state == PostState.LIVE.value)
            ).scalars()
            if (seen := metric_store.latest_visibility(session, row.id)) and not seen.reachable
        ]
        return self._from_rows(stuck)

    def _unmeasured(self, session: Session) -> Bucket:
        """Live posts with no view count on file, ever.

        Not "no observations": since publication records the audience by
        itself, a post can carry a reading and still have had nobody count its
        views. It is the view count that is missing, and the view count that
        nothing can be forecast without.
        """
        rows = list(
            session.execute(
                select(Post).where(
                    Post.state == PostState.LIVE.value,
                    ~select(Metric.id)
                    .where(Metric.post_id == Post.id, Metric.views.is_not(None))
                    .exists(),
                )
            ).scalars()
        )
        return self._from_rows(rows)

    def _from_rows(self, rows: list[Post]) -> Bucket:
        if not rows:
            return Bucket()
        moments = [
            ensure_utc(moment)
            for row in rows
            if (moment := row.published_at or row.state_changed_at) is not None
        ]
        return Bucket(count=len(rows), since=min(moments) if moments else self._clock.now())

    def campaign(self, campaign_id: uuid.UUID) -> CampaignView:
        with session_scope() as session:
            row = session.get(Campaign, campaign_id)
            if row is None:
                raise CrosError(
                    "campaign not found", entity_type="campaign", entity_id=str(campaign_id)
                )
            return self._view(session, row)

    def status(self) -> StatusView:
        with session_scope() as session:
            counts = {
                str(state): int(count)
                for state, count in session.execute(
                    select(Campaign.state, func.count()).group_by(Campaign.state)
                ).all()
            }
        return StatusView(
            kill_switch=self._kill_switch.state(),
            counts=counts,
            awaiting_human={state: counts[state] for state in AWAITING_HUMAN if counts.get(state)},
            generated_at=self._clock.now(),
        )

    def sweep_work(self, *, days: int = 7) -> SweepWorkReport:
        """What the sweeper has spent its ticks on, for a phone.

        The same report ``cli.sweep --report`` prints, through the same
        function. "Every decision from a phone" has been an invariant since
        M5, and the decision this one carries is the least glamorous and most
        expensive of them: whether to leave the automation running. An operator
        who can only answer that at a terminal answers it once a week.
        """
        return work_done(days=days, clock=self._clock)

    def clip_queue(self, *, limit: int = 10) -> list[ClipView]:
        """Clips waiting to be watched, oldest first.

        Oldest first, unlike the campaign queue, which ranks by what is worth
        doing. Nothing ranks clips: they are all equally finished, and a clip
        that has been waiting since Tuesday is the one to look at.
        """
        with session_scope() as session:
            rows = clip_store.in_state(session, ClipState.VIDEO_REVIEW_REQUIRED, limit=limit)
            return [self._clip_view(session, row) for row in rows]

    def clip(self, clip_id: uuid.UUID) -> ClipView:
        with session_scope() as session:
            return self._clip_view(session, clip_store.get(session, clip_id))

    def publish_queue(self, *, limit: int = 10) -> tuple[list[ClipView], list[PostView]]:
        """Two lists: clips with no channel chosen, and posts nobody has uploaded.

        Kept apart rather than merged into one "publishing" queue, because they
        wait on two different acts. The first needs a decision only the operator
        can make - nothing in CROS allocates a channel to a clip - and the second
        needs somebody to pick up their phone and post a file.
        """
        with session_scope() as session:
            clips = [
                self._clip_view(session, row)
                for row in clip_store.in_state(session, ClipState.HUMAN_APPROVED, limit=limit)
            ]
            posts = [
                self._post_view(session, row)
                for row in post_store.in_state(session, PostState.PENDING, limit=limit)
            ]
        return clips, posts

    def live_posts(self, *, limit: int = 10) -> list[PostView]:
        """Posts that are up, least recently measured first.

        The ordering is the value of the list. A post nobody has ever opened
        sorts above one measured this morning, because a second observation of
        an observed post adds a point to a series while the first observation of
        a post adds the series.
        """
        with session_scope() as session:
            rows = post_store.in_state(session, PostState.LIVE, limit=limit)
            views = [self._post_view(session, row) for row in rows]

        # Sorted here rather than in SQL: "never measured" is an absent row that
        # has to sort *first*, and the join that made it look like a very old
        # observation would be the same conflation of silence with a value that
        # the rest of M7 refuses.
        return sorted(views, key=self._measurement_key)

    @staticmethod
    def _measurement_key(view: PostView) -> tuple[bool, datetime]:
        if view.last_observed_at is None:
            return (False, view.published_at or datetime.min.replace(tzinfo=UTC))
        return (True, view.last_observed_at)

    def post(self, post_id: uuid.UUID) -> PostView:
        with session_scope() as session:
            return self._post_view(session, post_store.get(session, post_id))

    # =========================================================================
    # Inventory
    #
    # Linking a channel is not a decision about a campaign, so it is not the
    # button vocabulary's business (SPEC 4): nothing here moves any entity
    # through any state machine. It is here because the RE-EVALUATE card asks
    # the operator to go and make a channel, and until now the only way to
    # answer that was to walk to a terminal.
    # =========================================================================

    def accounts(self) -> list[AccountView]:
        with session_scope() as session:
            return [self._account_view(row) for row in account_store.all(session)]

    def sources(self) -> SourcesView:
        """What CROS is permitted to read automatically, and what it reads.

        Revoked and expired grants are included rather than filtered out. The
        question this card answers is "why is nothing arriving", and "consent
        for that host ran out on the 30th" is the answer, where an empty list
        would say the opposite of the truth.
        """
        with session_scope() as session:
            grants = consent_store.grants(session)
            listings = tuple(plan.listing_url for plan in consent_store.plans(session))
        return SourcesView(grants=grants, listings=listings, today=self.now().date())

    def stop_reading(self, *, domain: str, reason: str, by_user_id: int) -> str:
        """Withdraw consent for one host, from a phone.

        The one half of consent that belongs on a phone. Recording a grant is
        transcription of a reply and wants a keyboard; withdrawing one is urgent
        and wants whatever is in your hand - a platform that has asked you to
        stop should not have to wait until you are at a desk.

        Takes effect on the next sweep rather than mid-sweep, and that is the
        honest granularity: the source reads the grants once when it is built,
        which is what stops a permission changing halfway through a run.
        """
        self.authorise(by_user_id)
        with session_scope() as session:
            row = consent_store.revoke_grant(
                session, domain=domain, at=self.now(), reason=reason
            )
            return row.domain

    def link_account(
        self, *, platform: str, handle: str, by_user_id: int, **fields: Any
    ) -> AccountView:
        """Link one channel at ``UNKNOWN`` health.

        Never at ``HEALTHY``, whatever is passed: asserting that a channel is
        fit to publish is a separate act with its own recorded reason, and a
        path that could do both in one message would be a path where the
        reason is whatever was convenient to type.
        """
        self.authorise(by_user_id)
        with session_scope() as session:
            row = account_store.add(
                session,
                platform=platform,
                handle=handle,
                actor=Actor.human(str(by_user_id)),
                health=AccountHealth.UNKNOWN,
                **fields,
            )
            return self._account_view(row)

    def assert_health(self, account_id: uuid.UUID, *, reason: str, by_user_id: int) -> AccountView:
        """Declare a channel fit to publish. The reason is not optional.

        ``UNKNOWN`` blocks allocation (SPEC 49), so this is the act that makes a
        channel able to satisfy a campaign, and it is a claim about the world
        that CROS cannot check. The reason is the only record of who claimed it
        and why - the same bargain ``/kill`` strikes.
        """
        self.authorise(by_user_id)
        if not reason.strip():
            raise CrosError(
                "a health assertion needs a reason; nothing else records who "
                "claimed this channel was fit to publish",
                entity_type="account",
                entity_id=str(account_id),
            )
        with session_scope() as session:
            row = account_store.set_health(
                session,
                account_id,
                health=AccountHealth.HEALTHY,
                reason=reason,
                actor=Actor.human(str(by_user_id)),
            )
            return self._account_view(row)

    # =========================================================================
    # Presenting a decision
    # =========================================================================

    def present(self, campaign_id: uuid.UUID, *, to_user_id: int | None = None) -> DeliveredMessage:
        """Send one campaign with the buttons its current state allows.

        The tokens are minted and committed *before* the message is sent, and
        the message id is written back afterwards. The other order would send a
        keyboard whose buttons point at rows that a failed commit never
        created - a card that looks live and refuses every press.
        """
        view = self.campaign(campaign_id)
        # The remedy narrows the vocabulary; it never widens it. Every spec it
        # can select was already legal from ``view.state``, so a wrong remedy
        # on a row costs an oddly worded button and nothing more.
        specs = actions_for("campaign", view.state, remedy=view.remedy)
        # Offered only where there is a finding to release, which is why it is
        # asked of the gate rather than read off the state: REVIEW_REQUIRED is
        # one state holding campaigns parked for unrelated reasons, and a
        # "release the flag" button on a campaign parked for an unpriceable
        # payout would promise something it cannot do.
        questions = self._clearance_prompts(campaign_id, view.state)

        with session_scope() as session:
            buttons = tuple(
                self._actions.issue(
                    session,
                    spec=spec,
                    entity_id=campaign_id,
                    issued_to_user_id=to_user_id,
                    ttl=self._ttl,
                )
                for spec in specs
                if not spec.terminal
            )
            buttons += tuple(
                self._actions.offer_prompt(
                    session,
                    spec=question,
                    entity_id=campaign_id,
                    issued_to_user_id=to_user_id,
                    ttl=self._ttl,
                )
                for question in questions
            )
            # Terminal last, as ``actions_for`` already orders them: a button
            # that abandons the campaign should not be the one nearest the
            # thumb, and inserting the question above it keeps that true.
            buttons += tuple(
                self._actions.issue(
                    session,
                    spec=spec,
                    entity_id=campaign_id,
                    issued_to_user_id=to_user_id,
                    ttl=self._ttl,
                )
                for spec in specs
                if spec.terminal
            )

        # Above the card, never on it: the clauses can run to a page and the
        # card's buttons have to stay under the operator's thumb. Sent before
        # the tokens would expire and before anything is pressable, so there is
        # no window in which the decision is offered and the obligations have
        # not arrived.
        for page in unparsed_clause_messages(view):
            self._notifier.send(OutboundMessage(text=page))

        message = OutboundMessage(
            text=campaign_card(view, self._clock.now()),
            buttons=buttons,
        )
        delivered = self._notifier.send(message)

        if buttons:
            with session_scope() as session:
                for button in buttons:
                    self._actions.attach_message(session, button.action_id, delivered)
        return delivered

    def _clearance_prompts(self, campaign_id: uuid.UUID, state: str) -> tuple[PromptSpec, ...]:
        """The clearance question, when there is a finding for it to release.

        A failure to answer is swallowed on purpose. This is asked while
        drawing a card, and a gate that is unconfigured - or a database that
        blinked - should cost the operator one button, not the whole card
        including the buttons that would let them discard the campaign.
        """
        specs = prompts_for(CAMPAIGN_ENTITY, state)
        if not specs:
            return ()
        try:
            if not self._ethics.releasable(campaign_id):
                return ()
        except Exception as exc:
            logger.info(
                "control.clearance_unavailable",
                campaign_id=str(campaign_id),
                error=str(exc),
            )
            return ()
        return specs

    def present_clip(
        self, clip_id: uuid.UUID, *, to_user_id: int | None = None
    ) -> DeliveredMessage:
        """Send one clip, with the video where the video can be sent.

        Same order as :meth:`present`, for the same reason: tokens are minted
        and committed before the message goes out, so a keyboard never points
        at rows a failed commit did not create.

        The video is **uploaded**, not linked. It used to travel as a
        presigned URL for Telegram to fetch, which is elegant and does not work
        on this deployment: the object store listens on loopback, so the link
        resolves for every process in the system and for nobody at Telegram.
        The operator got a card with no video - and was asked to approve a clip
        they had not been shown. Bytes work regardless of where the bucket
        lives; the presigned URL stays as the fallback for a deployment whose
        store is publicly reachable.

        Where neither can be produced the card goes without the video and says
        so, which is the one thing that must never be silent.
        """
        view = self.clip(clip_id)
        specs = actions_for("clip", view.state)

        with session_scope() as session:
            buttons = tuple(
                self._actions.issue(
                    session,
                    spec=spec,
                    entity_id=clip_id,
                    issued_to_user_id=to_user_id,
                    ttl=self._ttl,
                )
                for spec in specs
            )

        text = clip_card(view)
        video = self._video_bytes(clip_id) if view.has_video else None
        media = None
        if video is None and view.has_video:
            media = self._video_url(clip_id)
        delivered = self._notifier.send(
            OutboundMessage(
                text=text,
                buttons=buttons,
                media_key=media,
                media_bytes=video,
                media_filename=f"clip-{str(clip_id)[:8]}.mp4",
                media_caption=text if (video is not None or media) else None,
            )
        )

        if buttons:
            with session_scope() as session:
                for button in buttons:
                    self._actions.attach_message(session, button.action_id, delivered)
        return delivered

    def present_publish_choice(
        self, clip_id: uuid.UUID, *, to_user_id: int | None = None
    ) -> DeliveredMessage:
        """An approved clip, and one button per channel it could go out as.

        The buttons are minted from the accounts table - one per channel that
        may actually be published as **and that this campaign's brief accepts** -
        and the account travels in the token's payload rather than in anything
        the phone sends back. The operator picks from a closed set CROS
        assembled; there is no message they can send that names a channel, which
        is the property the rest of the vocabulary has.

        Both filters are asked here *and* inside ``prepare_publication``. Not a
        rule kept in two places: the task is what enforces them, and this is what
        stops the card offering a button the task would refuse. An offer nobody
        can accept is worse than no offer - and the refused channels are named on
        the card rather than dropped, so one button where four were expected
        reads as an answer instead of a bug.
        """
        view = self.clip(clip_id)
        spec = spec_for(ControlAction.PREPARE_PUBLICATION)

        with session_scope() as session:
            choices = self._channel_choices(session, clip_id)
            buttons = tuple(
                self._actions.issue(
                    session,
                    spec=spec,
                    entity_id=clip_id,
                    issued_to_user_id=to_user_id,
                    ttl=self._ttl,
                    payload={"account_id": str(choice.account.account_id)},
                    label=f"Post as {choice.account.label}",
                )
                for choice in choices
                if choice.offered
            )

        delivered = self._notifier.send(
            OutboundMessage(text=publish_choice_card(view, choices), buttons=buttons)
        )
        if buttons:
            with session_scope() as session:
                for button in buttons:
                    self._actions.attach_message(session, button.action_id, delivered)
        return delivered

    def _channel_choices(self, session: Session, clip_id: uuid.UUID) -> list[ChannelChoice]:
        """Every publishable channel, and what this campaign's brief says about it.

        The brief's requirements are recomputed here rather than read back from
        the eligibility gate, for the reason ``publish_tasks`` recomputes them:
        the gate ran against the inventory as it was on the day the campaign was
        scored, and what the card needs is whether this channel meets the brief
        *now*. Both the account row and the parsed spec can have moved since.

        Health is filtered before the brief is consulted, and the two questions
        stay apart. A channel at ``UNKNOWN`` is not listed as "wrong for this
        campaign" - it is not publishable at all, whatever the brief says, and
        pointing the operator at a follower count would be pointing them at the
        wrong thing.
        """
        clip = clip_store.get(session, clip_id)
        rules = None
        if clip.campaign_id is not None:
            spec_row = campaign_rules_store.current(session, clip.campaign_id)
            if spec_row is not None:
                rules = campaign_rules_store.spec_of(spec_row)

        now = self._clock.now()
        choices: list[ChannelChoice] = []
        for account in account_store.all(session):
            if not AccountHealth(account.health).allows_publication:
                continue
            refusal: str | None = None
            if rules is not None:
                rejection = fails_brief(rules, account_kpi(account, now))
                refusal = None if rejection is None else rejection.detail
            choices.append(ChannelChoice(account=self._account_view(account), refusal=refusal))
        return choices

    def present_post(
        self, post_id: uuid.UUID, *, to_user_id: int | None = None
    ) -> DeliveredMessage:
        """One post, with the questions its state allows.

        Its buttons are offers to *ask* rather than transitions: pressing one
        puts a question on the screen with the keyboard aimed at it, and the
        answer is what moves anything. They are minted and committed before the
        card is sent for the same reason every other card's buttons are.
        """
        view = self.post(post_id)
        specs = prompts_for(POST_ENTITY, view.state)

        with session_scope() as session:
            buttons = tuple(
                self._actions.offer_prompt(
                    session,
                    spec=spec,
                    entity_id=post_id,
                    issued_to_user_id=to_user_id,
                    ttl=self._ttl,
                )
                for spec in specs
            )

        delivered = self._notifier.send(
            OutboundMessage(text=post_card(view, self._clock.now()), buttons=buttons)
        )
        if buttons:
            with session_scope() as session:
                for button in buttons:
                    self._actions.attach_message(session, button.action_id, delivered)
        return delivered

    def submit_brief(self, raw_brief: str, *, by_user_id: int) -> dict[str, Any]:
        """Accept a brief from the operator and walk it as far as it will go.

        Authorised like every other decision: an unlisted user cannot put a
        campaign into the system any more than they can approve one.

        The walk runs here rather than being left to the caller because a brief
        handed over and then left sitting at ``DISCOVERED`` would be the same
        silence this method exists to end - the operator handed it over *in
        order for something to happen*.
        """
        self.authorise(by_user_id)
        result = self._intake.submit(raw_brief, actor=Actor.human(str(by_user_id)))
        self._advance(uuid.UUID(str(result["campaign_id"])))
        return result

    def submit_media(
        self,
        data: bytes,
        *,
        by_user_id: int,
        media_type: str = "video/mp4",
        note: str = "",
        campaign_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Store a video the operator sent, and index it if this machine can.

        The walk is attempted and its failure is *reported*, not raised. On the
        container stack it fails predictably and for a good reason:
        transcription runs on faster-whisper against the operator's GPU, and
        the image deliberately does not ship it. Storing the video still
        succeeded, and the asset sits at ``STORED`` where the host can pick it
        up - so the honest answer is "kept it, here is what is left to do",
        not an exception that loses the upload.
        """
        self.authorise(by_user_id)
        result = self._media.submit(data, media_type=media_type, note=note, campaign_id=campaign_id)
        asset_id = uuid.UUID(str(result["asset_id"]))

        try:
            from cros.infrastructure.workers.pipeline import advance_asset

            walk = advance_asset(asset_id)
            result["walk"] = walk.summary()
            result["state"] = walk.finished_in
            result["error"] = walk.error
        except Exception as exc:  # pragma: no cover - the walk carries its own errors
            logger.info("control.asset_walk_failed", asset_id=str(asset_id), error=str(exc))
            result["error"] = str(exc)
        return result

    def submit_drive(
        self, link: str, *, by_user_id: int, campaign_id: uuid.UUID | None = None
    ) -> list[dict[str, Any]]:
        """Pull source footage out of Drive and index what lands.

        Run here rather than dispatched, for the reason an uploaded video is:
        ingestion writes a temp file and the worker is a different container
        with a different filesystem. The *indexing* after each file is
        attempted the same way, and its failure is reported on the file rather
        than raised - a folder of ten videos must not lose nine because the
        machine that has the GPU is not this one.
        """
        self.authorise(by_user_id)
        from cros.infrastructure.workers.asset_tasks import ingest_from_drive
        from cros.infrastructure.workers.pipeline import advance_asset

        outcomes = ingest_from_drive(link, campaign_id=campaign_id)
        for outcome in outcomes:
            asset_id = outcome.get("asset_id")
            if not asset_id:
                continue
            try:
                walk = advance_asset(uuid.UUID(str(asset_id)))
                outcome["state"] = walk.finished_in
                outcome["error"] = walk.error
            except Exception as exc:  # pragma: no cover - the walk carries its own
                logger.info("control.drive_walk_failed", asset_id=asset_id, error=str(exc))
                outcome["error"] = str(exc)
        return outcomes

    def send(self, text: str, buttons: Sequence[ActionButton] = ()) -> DeliveredMessage:
        """Deliver plain text - a queue summary, a status card, a refusal."""
        return self._notifier.send(OutboundMessage(text=text, buttons=tuple(buttons)))

    # =========================================================================
    # Acting on a decision
    # =========================================================================

    def press(self, action_id: uuid.UUID, *, by_user_id: int) -> PressOutcome:
        """Consume one token and do what it authorised.

        Two shapes of button reach this. Most name a transition and make it.
        A few name a *question* - the URL a post went live at, a view count -
        and pressing one of those puts the question on the screen instead;
        nothing moves until an answer arrives. Which kind this is is decided by
        the vocabulary, never by anything the phone sent.
        """
        self.authorise(by_user_id)

        with session_scope() as session:
            consumed = self._actions.consume(session, action_id=action_id, by_user_id=by_user_id)
            prompt = prompt_for(consumed.action)
            if prompt is not None:
                outcome = self._ask(session, consumed, prompt)
            else:
                spec = self._spec_of(consumed)
                self._ensure_allowed(spec)
                outcome = self._apply(session, consumed, spec, by_user_id=by_user_id)

        # Outside the transaction: every one of these is a network call.
        self._strip_keyboard(outcome)
        if outcome.asked is not None:
            self._say(outcome.asked)
        if outcome.follow_with_post is not None:
            self._present_quietly(outcome.follow_with_post, to_user_id=by_user_id)
        if outcome.applied:
            self._dispatch(outcome)
        return outcome

    def reply(
        self, *, chat_id: int, message_id: int, text: str, by_user_id: int
    ) -> ReplyOutcome | None:
        """Match a typed message to the question it answers, and record it.

        ``None`` when the message answers no live question of ours, and callers
        must treat that as ordinary: a reply to something else in the chat is a
        person talking, not a malformed command, and the control plane says
        nothing back to it.

        The order is the whole of the design. The value is **read and parsed
        before the token is claimed**, so a mistyped number costs a sentence and
        leaves the question standing - unlike a button, where pressing the wrong
        one is a decision and spends the card. Only once the answer is a value
        of the declared kind is the token claimed, exactly once, and only then
        is anything recorded.
        """
        self.authorise(by_user_id)

        with session_scope() as session:
            pending = self._actions.find_prompt(session, chat_id=chat_id, message_id=message_id)
        if pending is None:
            return None

        spec = prompt_for(pending.action)
        if spec is None:
            # A row written by a build that knew an action this one does not.
            # Refusing is the only safe answer, and it is worth a sentence:
            # the operator is looking at a question nothing here can honour.
            logger.warning("control.reply_unknown_action", action=pending.action)
            return ReplyOutcome(
                action=pending.action,
                entity_type=pending.entity_type,
                entity_id=pending.entity_id,
                applied=False,
                spent=False,
                message="That question came from a different version of CROS. Ask again.",
            )

        try:
            value = parse_reply(spec.kind, text)
        except CrosError as exc:
            logger.info(
                "control.reply_unreadable",
                action=spec.action.value,
                kind=spec.kind.value,
                code=exc.code,
            )
            return ReplyOutcome(
                action=spec.action,
                entity_type=spec.entity_type,
                entity_id=pending.entity_id,
                applied=False,
                spent=False,
                message=rejected_answer_line(exc),
            )

        with session_scope() as session:
            consumed = self._actions.consume(
                session, action_id=pending.action_id, by_user_id=by_user_id
            )
            outcome = self._record(session, consumed, spec, value, by_user_id=by_user_id)

        # Outside the transaction, for the reason ``press`` dispatches outside
        # its own: this is a network call to a broker. A pressed button that
        # re-enters the pipeline is followed by a walk, and an *answered*
        # question that does the same must be too - otherwise the clearance is
        # recorded, the campaign sits in the gate, and nothing runs it.
        if outcome.applied and outcome.entity_type == CAMPAIGN_ENTITY:
            self._advance(outcome.entity_id)
        return outcome

    def _ask(self, session: Session, consumed: ConsumedAction, prompt: PromptSpec) -> PressOutcome:
        """Mint the question. Nothing is moved and nothing is recorded yet.

        The state is checked *now*, before the question goes out, so an operator
        is not asked for the URL of a post somebody already confirmed at a
        terminal. It is checked again when the answer arrives, because the
        interesting window is the one between the two.

        The sibling buttons are voided first and the prompt minted after, so the
        card's other offer - "could not post it" - stops being live while the
        question that replaced it does not. One card, one decision, as
        everywhere else.
        """
        state = self._state_of(session, prompt.entity_type, consumed.entity_id)
        if state != prompt.expected_state:
            return self._refused_prompt(
                consumed,
                prompt,
                ActionStateMismatchError(
                    f"{prompt.entity_type} is no longer in the state the button was drawn for",
                    entity_type=prompt.entity_type,
                    entity_id=str(consumed.entity_id),
                    expected=prompt.expected_state,
                    actual=state,
                ),
                from_state=state,
            )

        voided = self._actions.void_siblings(session, consumed)
        prompt_id = self._actions.issue_prompt(
            session,
            spec=prompt,
            entity_id=consumed.entity_id,
            issued_to_user_id=consumed.consumed_by_user_id,
            ttl=self._ttl,
        )
        self._actions.record_consumption(
            session,
            consumed,
            outcome={
                "asked": prompt.kind.value,
                "prompt_id": str(prompt_id),
                "siblings_voided": voided,
            },
        )

        return PressOutcome(
            action=prompt.action,
            entity_type=prompt.entity_type,
            entity_id=consumed.entity_id,
            # Nothing has been applied - that is what the question is for - but
            # the press was honoured, and reporting it as a refusal would send
            # the operator looking for what went wrong.
            applied=False,
            from_state=state,
            to_state=None,
            message=f"{prompt.label}\nWaiting for your reply below.",
            delivered=consumed.delivered,
            asked=PendingQuestion(prompt_id=prompt_id, spec=prompt),
        )

    def _record(
        self,
        session: Session,
        consumed: ConsumedAction,
        spec: PromptSpec,
        value: str | int,
        *,
        by_user_id: int,
    ) -> ReplyOutcome:
        """Hand the answered value to the code that owns what it means.

        Not written out here, for the reason clip decisions are not: the
        publishing and measurement modules carry the state checks, the audit
        events, the refusal of an empty URL, the automatic quarantine on a
        takedown and the kill-switch asymmetry. A second copy of any of that in
        the control plane would be a second thing to keep right.
        """
        actor = Actor.human(str(by_user_id))
        state = self._state_of(session, spec.entity_type, consumed.entity_id)

        if state != spec.expected_state:
            logger.info(
                "control.reply_refused",
                action=spec.action.value,
                entity_id=str(consumed.entity_id),
                expected=spec.expected_state,
                actual=state,
            )
            return ReplyOutcome(
                action=spec.action,
                entity_type=spec.entity_type,
                entity_id=consumed.entity_id,
                applied=False,
                # Spent, and deliberately: an answer that arrived too late is a
                # used card, not a re-armed one, or the same stale question
                # could be answered for ever.
                spent=True,
                message=refusal_line(
                    ActionStateMismatchError(
                        f"the {spec.entity_type} has moved on",
                        entity_type=spec.entity_type,
                        entity_id=str(consumed.entity_id),
                        expected=spec.expected_state,
                        actual=state,
                    )
                ),
            )

        try:
            self._apply_answer(spec, consumed.entity_id, value, actor=actor)
        except CrosError as exc:
            logger.info(
                "control.reply_rejected",
                action=spec.action.value,
                entity_id=str(consumed.entity_id),
                code=exc.code,
            )
            return ReplyOutcome(
                action=spec.action,
                entity_type=spec.entity_type,
                entity_id=consumed.entity_id,
                applied=False,
                spent=True,
                message=refusal_line(exc),
            )

        self._actions.record_consumption(
            session,
            consumed,
            outcome={"answered": spec.kind.value, "value": str(value)},
        )
        logger.info(
            "control.reply_applied",
            action=spec.action.value,
            entity_id=str(consumed.entity_id),
        )
        return ReplyOutcome(
            action=spec.action,
            entity_type=spec.entity_type,
            entity_id=consumed.entity_id,
            applied=True,
            spent=True,
            message=answered_line(spec, value, consumed.entity_id),
        )

    def _apply_answer(
        self, spec: PromptSpec, entity_id: uuid.UUID, value: str | int, *, actor: Actor
    ) -> None:
        """Route one answered question. The vocabulary is closed, so this is."""
        if spec.action is ControlAction.CONFIRM_PUBLISHED:
            self._posts.confirm(entity_id, url=str(value), actor=actor)
        elif spec.action is ControlAction.PUBLISH_FAILED:
            self._posts.fail(entity_id, reason=str(value), actor=actor)
        elif spec.action is ControlAction.OBSERVE_VIEWS:
            self._posts.observe(entity_id, views=int(value), actor=actor)
        elif spec.action is ControlAction.CLEAR_ETHICAL_FLAG:
            self._ethics.clear(entity_id, reason=str(value), actor=actor)
        else:  # pragma: no cover - a spec added without a route
            raise CrosError(
                f"No route for answered action {spec.action.value}",
                entity_type=spec.entity_type,
                entity_id=str(entity_id),
            )

    def _refused_prompt(
        self,
        consumed: ConsumedAction,
        prompt: PromptSpec,
        error: CrosError,
        *,
        from_state: str,
    ) -> PressOutcome:
        """A press that asked nothing because the entity had moved on."""
        logger.info(
            "control.press_refused",
            action=prompt.action.value,
            entity_id=str(consumed.entity_id),
            code=error.code,
        )
        return PressOutcome(
            action=prompt.action,
            entity_type=prompt.entity_type,
            entity_id=consumed.entity_id,
            applied=False,
            from_state=from_state,
            to_state=None,
            message=refusal_line(error),
            delivered=consumed.delivered,
        )

    def _state_of(self, session: Session, entity_type: str, entity_id: uuid.UUID) -> str:
        """The state an entity is in right now, for a card that is about to act.

        Only the kinds that carry prompts. A default branch returning something
        plausible would turn "this build does not know that entity" into a
        state comparison that quietly succeeds.
        """
        if entity_type == POST_ENTITY:
            return post_store.get(session, entity_id).state
        if entity_type == CLIP_ENTITY:
            return clip_store.get(session, entity_id).state
        if entity_type == CAMPAIGN_ENTITY:
            row = session.get(Campaign, entity_id)
            if row is None:
                raise CrosError(
                    "campaign not found", entity_type=entity_type, entity_id=str(entity_id)
                )
            return row.state
        raise CrosError(
            f"No state is readable for {entity_type}",
            entity_type=entity_type,
            entity_id=str(entity_id),
        )

    def _say(self, question: PendingQuestion) -> None:
        """Put the question on the screen and remember which message it is.

        Best effort about *delivery* and strict about the consequence: if the
        message does not go out, the prompt is never attached to one, and an
        unattached prompt is unreachable - :meth:`ActionStore.find_prompt` looks
        up by message id and there is nothing to find. So a failure here fails
        closed, ages out on its own, and costs the operator one fresh card.
        """
        try:
            delivered = self._notifier.send(
                OutboundMessage(
                    text=question.spec.question,
                    force_reply=True,
                    input_placeholder=question.spec.placeholder,
                )
            )
        except Exception as exc:
            logger.error(
                "control.question_undelivered",
                action=question.spec.action.value,
                error=str(exc),
            )
            return

        with session_scope() as session:
            self._actions.attach_message(session, question.prompt_id, delivered)

    def _present_quietly(self, post_id: uuid.UUID, *, to_user_id: int) -> None:
        """Follow a press with a card, without letting the card break the press.

        The decision has already committed by the time this runs. An exception
        raised here would report a successful preparation as a failure, which is
        the one reading of it that would make an operator try again.
        """
        try:
            self.present_post(post_id, to_user_id=to_user_id)
        except Exception as exc:
            logger.warning("control.follow_card_failed", post_id=str(post_id), error=str(exc))

    def _spec_of(self, consumed: ConsumedAction) -> ActionSpec:
        """The action the token names, checked against the token it came from.

        A row written by a different build could name an action whose expected
        state has since changed. Refusing is the only safe answer: the operator
        pressed a button that meant something this process no longer means.
        """
        spec = spec_for(consumed.action)
        if (
            spec.entity_type != consumed.entity_type
            or spec.expected_state != consumed.expected_state
        ):
            raise CrosError(
                "Stored action no longer matches this build's vocabulary",
                action=consumed.action.value,
                stored_entity_type=consumed.entity_type,
                stored_expected_state=consumed.expected_state,
                current_expected_state=spec.expected_state,
            )
        return spec

    def _ensure_allowed(self, spec: ActionSpec) -> None:
        """The kill switch stops advancement, not withdrawal.

        An action that moves a campaign toward publication is critical work and
        is refused while the switch is on - approving one, or releasing one back
        into the gates, would be exactly the advancement the operator halted.

        An action that ends a campaign is not. Rejecting or discarding reduces
        what the system will do, and an operator who has just thrown the switch
        is the one person who should still be able to clear a queue. Blocking
        that would make the switch harder to use in the emergency it exists
        for, while preventing nothing.
        """
        if spec.terminal:
            return
        if spec.entity_type == CLIP_ENTITY:
            # Guarded, but not here. ``approve_clip_guarded`` owns the check for
            # clips and records it under its own name; doing it twice would put
            # two blocks in the audit log for one press, the first of them
            # filed under a campaign operation this was not.
            return
        ensure_operations_allowed("advance_campaign_gate")

    def _apply(
        self,
        session: Session,
        consumed: ConsumedAction,
        spec: ActionSpec,
        *,
        by_user_id: int,
    ) -> PressOutcome:
        actor = Actor.human(str(by_user_id))
        if spec.entity_type == CLIP_ENTITY:
            return self._apply_clip(session, consumed, spec, actor=actor)

        view = self._view(session, self._campaign_row(session, consumed.entity_id))

        try:
            from_state = self._transitions.transition(
                session,
                entity_type=spec.entity_type,
                entity_id=consumed.entity_id,
                to_state=spec.target_state,
                expected_from=spec.expected_state,
                actor=actor,
                reason=spec.reason,
                event_type=spec.event_type,
                output={"action": spec.action.value, "user_id": by_user_id},
            )
        except (ActionStateMismatchError, StateMachineError) as exc:
            # Committed, not rolled back. The transition applier has already
            # written the refusal event, and the token stays consumed: a button
            # that arrived too late is spent, not re-armed. Rolling back here
            # would restore it and let the same stale press be retried for ever.
            logger.info(
                "control.press_refused",
                action=spec.action.value,
                campaign_id=str(consumed.entity_id),
                code=exc.code,
            )
            return PressOutcome(
                action=spec.action,
                entity_type=spec.entity_type,
                entity_id=consumed.entity_id,
                applied=False,
                from_state=view.state,
                to_state=None,
                message=refusal_line(exc),
                delivered=consumed.delivered,
            )

        final_state = spec.target_state
        if spec.follow_up is not None:
            self._transitions.transition(
                session,
                entity_type=spec.entity_type,
                entity_id=consumed.entity_id,
                to_state=spec.follow_up.target_state,
                expected_from=spec.target_state,
                actor=Actor.system("control_plane"),
                reason=spec.follow_up.reason,
                event_type=spec.follow_up.event_type,
            )
            final_state = spec.follow_up.target_state

        voided = self._actions.void_siblings(session, consumed)
        self._actions.record_consumption(
            session,
            consumed,
            outcome={
                "from_state": from_state,
                "to_state": final_state,
                "siblings_voided": voided,
            },
        )

        return PressOutcome(
            action=spec.action,
            entity_type=spec.entity_type,
            entity_id=consumed.entity_id,
            applied=True,
            from_state=from_state,
            to_state=final_state,
            message=applied_line(spec, view.title, from_state, final_state),
            delivered=consumed.delivered,
        )

    def _apply_clip(
        self,
        session: Session,
        consumed: ConsumedAction,
        spec: ActionSpec,
        *,
        actor: Actor,
    ) -> PressOutcome:
        """Hand the decision to the code that owns it.

        Not a transition written out here. ``clip_tasks`` already carries the
        state check, the audit event, the refusal of an empty rejection reason
        and the kill-switch asymmetry; a second copy of that in the control
        plane would be a second thing to keep in step with SPEC 25.

        The consequence worth knowing: the decision commits in the decider's own
        transaction, so the token bookkeeping below is a separate commit. A
        crash between them leaves a decided clip whose button was never marked
        spent - which the ``expected_from`` on that button turns into a refusal
        the next time it is pressed, not a second decision.
        """
        view = self._clip_view(session, clip_store.get(session, consumed.entity_id))

        if view.state != spec.expected_state:
            # Checked here rather than left to the decider. ``clip_tasks``
            # refuses a clip in the wrong state with a plain ``CrosError``,
            # which is right for a CLI and wrong for a button: a card sitting
            # in scrollback is pressed after the clip moved on all the time,
            # and that is an ordinary event owed a sentence, not an exception.
            return self._refused_clip(
                consumed,
                spec,
                ActionStateMismatchError(
                    "clip is no longer in the state the button was drawn for",
                    entity_type=CLIP_ENTITY,
                    entity_id=str(consumed.entity_id),
                    expected=spec.expected_state,
                    actual=view.state,
                ),
                from_state=view.state,
            )

        prepared: dict[str, Any] | None = None
        try:
            if spec.action is ControlAction.APPROVE_CLIP:
                self._clips.approve(consumed.entity_id, actor=actor)
            elif spec.action is ControlAction.PREPARE_PUBLICATION:
                try:
                    prepared = self._prepare(consumed)
                except CrosError as exc:
                    # Wider than the two clip decisions, and only here. Preparing
                    # runs a whole task - it reads the account, checks its health,
                    # signs a link - and each of those refuses with a plain
                    # ``CrosError``. A channel that has since been quarantined is
                    # an ordinary thing for an operator to press and is owed a
                    # sentence, not a traceback in the poll loop.
                    #
                    # Narrow on purpose: the kill switch and a missing decider
                    # must still come *out* of press(), because the transport
                    # answers those against the button that is spinning and the
                    # tests that pin that behaviour are pinning a contract.
                    return self._refused_clip(consumed, spec, exc, from_state=view.state)
            else:
                self._clips.reject(consumed.entity_id, reason=spec.reason, actor=actor)
        except (ActionStateMismatchError, StateMachineError) as exc:
            return self._refused_clip(consumed, spec, exc, from_state=view.state)

        voided = self._actions.void_siblings(session, consumed)
        self._actions.record_consumption(
            session,
            consumed,
            outcome={
                "from_state": view.state,
                "to_state": spec.target_state,
                "siblings_voided": voided,
            },
        )

        message = (
            applied_line(spec, f"clip {view.clip_id}", view.state, spec.target_state)
            if prepared is None
            else "\n".join(prepared_lines(prepared))
        )
        return PressOutcome(
            action=spec.action,
            entity_type=spec.entity_type,
            entity_id=consumed.entity_id,
            applied=True,
            from_state=view.state,
            to_state=spec.target_state,
            message=message,
            delivered=consumed.delivered,
            follow_with_post=(None if prepared is None else uuid.UUID(str(prepared["post_id"]))),
        )

    def _prepare(self, consumed: ConsumedAction) -> dict[str, Any]:
        """Hand the clip to the publisher, as the account the button named.

        The account comes off the *token*, which is where the card put it when
        it was rendered - not from anything the phone sent, and not from a
        lookup done now. So the channel prepared for is the channel whose name
        was on the button the operator read, even if the accounts table has
        changed underneath them since.
        """
        account_id = consumed.payload.get("account_id")
        if not account_id:
            raise CrosError(
                "this button names no channel, so it cannot be honoured",
                remediation="ask for a fresh card with /publish",
                entity_type=CLIP_ENTITY,
                entity_id=str(consumed.entity_id),
            )
        return self._posts.prepare(consumed.entity_id, uuid.UUID(str(account_id)))

    def _refused_clip(
        self,
        consumed: ConsumedAction,
        spec: ActionSpec,
        error: CrosError,
        *,
        from_state: str,
    ) -> PressOutcome:
        """A clip press that changed nothing, explained.

        The token stays consumed, exactly as on the campaign path: a button
        that arrived too late is spent, not re-armed, or the same stale press
        could be retried for ever.
        """
        logger.info(
            "control.press_refused",
            action=spec.action.value,
            clip_id=str(consumed.entity_id),
            code=error.code,
        )
        return PressOutcome(
            action=spec.action,
            entity_type=spec.entity_type,
            entity_id=consumed.entity_id,
            applied=False,
            from_state=from_state,
            to_state=None,
            message=refusal_line(error),
            delivered=consumed.delivered,
        )

    def _strip_keyboard(self, outcome: PressOutcome) -> None:
        """Replace the card with its own text and no buttons.

        Best effort. The token is already spent, so a failure here costs a
        cosmetic redraw and nothing else - and an exception raised now would
        report a successful approval as a failure.
        """
        if outcome.delivered is None:
            return
        try:
            self._notifier.edit(
                outcome.delivered,
                OutboundMessage(text=outcome.message, buttons=()),
            )
        except Exception as exc:
            logger.warning(
                "control.strip_keyboard_failed",
                entity_type=outcome.entity_type,
                entity_id=str(outcome.entity_id),
                error=str(exc),
            )

    def _dispatch(self, outcome: PressOutcome) -> None:
        """Ask for the pipeline to carry on from wherever the action left it.

        Only for the states something downstream handles. Approving a campaign
        parks it at ``MANUAL_JOIN_REQUIRED`` waiting for a person to go and
        join it, and nothing should be queued for that - the next step is the
        operator's, not the system's.
        """
        if outcome.entity_type != CAMPAIGN_ENTITY:
            # Nothing follows a decided clip. Approving one hands it to M6,
            # which does not exist; queueing a walk for it would be queueing
            # work for a publisher nobody has written.
            return
        if outcome.to_state not in (CampaignState.DEDUPED, CampaignState.ETHICAL_REVIEW):
            return
        self._advance(outcome.entity_id)

    def _advance(self, campaign_id: uuid.UUID) -> None:
        """Ask for the walk, and never let its failure undo what was decided.

        The transition is already committed by the time this runs. A broker
        that is down must therefore be logged and survived: raising here would
        report a refusal for a decision the database has already accepted.
        """
        try:
            note = self._dispatcher.advance(campaign_id)
        except Exception as exc:
            logger.error(
                "control.dispatch_failed",
                campaign_id=str(campaign_id),
                error=str(exc),
            )
            return
        logger.info("control.dispatched", campaign_id=str(campaign_id), note=note)

    # =========================================================================
    # The switch
    # =========================================================================

    def kill(self, *, reason: str, by_user_id: int) -> KillSwitchState:
        """Stop all critical work. Never automatic, never on a timer."""
        self.authorise(by_user_id)
        state = self._kill_switch.activate(reason=reason, actor=f"telegram:{by_user_id}")
        logger.warning("control.kill_switch_activated", user_id=by_user_id, reason=reason)
        return state

    def resume(self, *, reason: str, by_user_id: int) -> KillSwitchState:
        """Release the switch. An explicit human act, and only ever that."""
        self.authorise(by_user_id)
        state = self._kill_switch.deactivate(reason=reason, actor=f"telegram:{by_user_id}")
        logger.warning("control.kill_switch_deactivated", user_id=by_user_id, reason=reason)
        return state

    def kill_switch_state(self) -> KillSwitchState:
        return self._kill_switch.state()

    # =========================================================================
    # Helpers
    # =========================================================================

    def _clip_view(self, session: Session, row: Clip) -> ClipView:
        """Flatten a clip row into the value the renderer works from.

        The template name is looked up rather than stored on the clip, and a
        template that has since been deleted shows nothing instead of failing:
        a card is not the place to discover a foreign key problem.
        """
        template = None
        if row.template_id is not None:
            found = session.get(Template, row.template_id)
            if found is not None:
                template = f"{found.name} v{found.version}"

        campaign_title = None
        if row.campaign_id is not None:
            campaign = session.get(Campaign, row.campaign_id)
            if campaign is not None:
                campaign_title = campaign.title

        return ClipView(
            clip_id=row.id,
            state=row.state,
            content_type=row.content_type,
            template=template,
            duration_s=row.duration_s,
            width=row.width,
            height=row.height,
            size_bytes=row.size_bytes,
            campaign_title=campaign_title,
            state_reason=row.state_reason,
            has_video=self._video_url(row.id, storage_key=row.storage_key) is not None,
            hook_card=row.hook_card,
            edit_notes=edit_notes_of(row.render_plan, row.assembled_from),
        )

    def _video_bytes(self, clip_id: uuid.UUID) -> bytes | None:
        """The rendered clip itself, when it is small enough to hand over.

        ``None`` on every failure rather than raising: a card that cannot carry
        its video is worth sending without one - the operator can still read the
        QC result and open it from the terminal - and a card that cannot be sent
        at all is a decision nobody gets to make.

        The size check is Telegram's, not ours. Bot uploads are capped at 50 MB
        and the clips this system cuts are under one, so the guard exists for
        the day a template renders something long rather than for today.
        """
        if self._storage is None:
            return None
        with session_scope() as session:
            clip = clip_store.get(session, clip_id)
            key = clip.storage_key
        if not key:
            return None
        try:
            # The port returns a stream: a clip is megabytes and the adapter
            # deliberately does not decide to hold one in memory for its caller.
            data = self._storage.get(key).read()
        except Exception as exc:
            logger.info("control.video_read_failed", clip_id=str(clip_id), error=str(exc))
            return None
        if len(data) > MAX_UPLOAD_BYTES:
            logger.info(
                "control.video_too_large_to_upload",
                clip_id=str(clip_id),
                bytes=len(data),
            )
            return None
        return data

    def _video_url(self, clip_id: uuid.UUID, *, storage_key: str | None = None) -> str | None:
        """A short-lived URL for the clip's file, or ``None``.

        ``None`` for three ordinary reasons - no storage provider is wired, the
        clip has no file yet, or the provider could not sign one - and the card
        treats all three the same way, because the operator's situation is the
        same in all three: there is no video to watch here.
        """
        if self._storage is None:
            return None
        if storage_key is None:
            with session_scope() as session:
                row = session.get(Clip, clip_id)
                storage_key = None if row is None else row.storage_key
        if storage_key is None:
            return None
        try:
            return self._storage.presigned_url(storage_key)
        except Exception as exc:
            logger.warning("control.presign_failed", clip_id=str(clip_id), error=str(exc))
            return None

    def _post_view(self, session: Session, row: Post) -> PostView:
        """One post as data, with its measurement history summarised.

        The two measurement fields are read together and set together. A count
        without a latest value, or a value without the count behind it, would
        let the card imply one observation where there were nine or nine where
        there was one - and "how often has anybody looked at this" is exactly
        what the card is for.
        """
        account = session.get(Account, row.account_id)
        campaign = session.get(Campaign, row.campaign_id) if row.campaign_id is not None else None
        latest = metric_store.latest_for(session, row.id)
        observations = int(
            session.execute(
                select(func.count()).select_from(Metric).where(Metric.post_id == row.id)
            ).scalar_one()
        )

        return PostView(
            post_id=row.id,
            state=row.state,
            platform=row.platform,
            account_label=(
                f"{account.platform}:{account.handle}"
                if account is not None
                # An account row cannot actually vanish - the foreign key is
                # ON DELETE RESTRICT - so this is the honest reading of a row
                # loaded outside its own transaction rather than a real state.
                else f"{row.platform}:unknown"
            ),
            clip_id=row.clip_id,
            campaign_title=campaign.title if campaign is not None else None,
            url=row.url,
            caption=row.caption,
            published_at=ensure_utc(row.published_at) if row.published_at else None,
            state_reason=row.state_reason,
            last_views=latest.views if latest is not None else None,
            last_observed_at=(ensure_utc(latest.observed_at) if latest is not None else None),
            observations=observations,
            # Not ``latest.visibility``: the newest row is often a human's
            # typed view count, which asserts nothing about the audience, and
            # letting that silence erase what the platform said an hour before
            # would turn a known problem back into an unexamined one.
            visibility=(
                value.value.lower()
                if (value := metric_store.latest_visibility(session, row.id))
                else None
            ),
        )

    def _account_view(self, row: Account) -> AccountView:
        """Flatten an account row, naming what eligibility still cannot test.

        The same list ``cli.accounts --check`` prints, from the same constant,
        so the card and the terminal never disagree about what is missing.
        """
        unestablished = tuple(
            label for label, field in TESTABLE_FIELDS if getattr(row, field) is None
        )
        health = AccountHealth(row.health)
        return AccountView(
            account_id=row.id,
            platform=row.platform,
            handle=row.handle,
            health=row.health,
            allocatable=health.allows_allocation,
            unestablished=unestablished,
            followers=row.followers,
            niches=tuple(row.niches) if row.niches else (),
        )

    @staticmethod
    def _campaign_row(session: Session, campaign_id: uuid.UUID) -> Campaign:
        row = session.get(Campaign, campaign_id)
        if row is None:
            raise CrosError(
                "campaign not found", entity_type="campaign", entity_id=str(campaign_id)
            )
        return row

    @staticmethod
    def _view(session: Session, row: Campaign) -> CampaignView:
        """Flatten a row into the value the renderer works from.

        The score is rehydrated into the domain object rather than read column
        by column, so the card and the CLI describe a campaign with the same
        code.

        The spec is fetched once and two things are read off it. It used to be
        fetched inside the deadline helper, which was fine while the deadline
        was the only thing the card wanted from it; a second lookup for the
        clauses would be the same row read twice per card and ten times per
        queue.
        """
        score_row = score_store.current(session, row.id)
        rules_row = campaign_rules_store.current(session, row.id)
        spec = None if rules_row is None else campaign_rules_store.spec_of(rules_row)
        return CampaignView(
            campaign_id=row.id,
            title=row.title,
            state=row.state,
            advertiser=row.advertiser,
            url=row.url,
            state_reason=row.state_reason,
            score=None if score_row is None else score_store.score_of(score_row),
            ends_at=row.ends_at or _spec_deadline(spec),
            remedy=None if row.review_remedy is None else Remedy(row.review_remedy),
            unparsed_clauses=() if spec is None else spec.unparsed_clauses,
        )


def _spec_deadline(spec: RulesSpec | None) -> datetime | None:
    """The campaign row's end date is authoritative; this is the fallback.

    ``PublicationRules.ends_at`` is a free-text string as the parser found it,
    so it is parsed leniently and dropped when it does not yield an *aware*
    date. A deadline CROS cannot read is rendered as "no end date was parsed",
    which is the truth; guessing one would put a countdown on a screen that
    nothing supports.

    A date with no offset is dropped for the same reason it is refused
    everywhere else in CROS: "closes on the 1st" is up to 26 hours wide, and a
    countdown built on it would be confidently wrong rather than absent.
    """
    if spec is None:
        return None
    raw = spec.publication.ends_at
    if not raw:
        return None
    try:
        return ensure_utc(datetime.fromisoformat(raw))
    except (ValueError, CrosError):
        return None
