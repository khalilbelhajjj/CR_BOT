"""What the control plane shows, as data (SPEC 4, SPEC 46).

These carry everything a message needs and nothing a message does not. They are
plain values, so :mod:`cros.control.render` is a pure function of them and can
be tested against a hand-built view with no database in sight.

The rule they exist to enforce: **the renderer never touches an ORM row.** A
renderer holding a live row can lazy-load a relationship halfway through
formatting a message, which turns "draw a card" into a query nobody can see.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from cros.campaign.discovery import FetchGrant
from cros.core.domain.enums import PostVisibility, Remedy
from cros.core.economics import CampaignScore
from cros.core.economics.market import MarketSnapshot, MarketVerdict
from cros.core.scoring.models import ScoreCard
from cros.core.services.kill_switch import KillSwitchState


@dataclass(frozen=True, slots=True)
class CampaignView:
    """One campaign, as much of it as an operator needs to decide."""

    campaign_id: uuid.UUID
    title: str
    state: str
    advertiser: str | None = None
    url: str | None = None
    #: Why the campaign is where it is - the reason written by whatever moved
    #: it. For a parked campaign this is the whole message.
    state_reason: str | None = None
    #: ``None`` only when there is no brief on file to price. A campaign parked
    #: before it reached the economic engine has no *stored* score, and used to
    #: show nothing at all here - which was 81 of 82 parked campaigns showing no
    #: number on the one screen they are triaged from. It now carries the
    #: estimate instead, with ``score_is_estimate`` set.
    score: CampaignScore | None = None
    #: Whether ``score`` was priced on the spot rather than read off the row the
    #: scoring gate wrote.
    #:
    #: **Load-bearing, not decoration.** A stored score is an audited artefact
    #: pinned to the content hash it judged; an estimate is arithmetic on the
    #: spec as it stands right now, for a campaign the gates have not passed.
    #: They are worth the same when reading a rate and are not the same thing
    #: when arguing about a decision later, so every renderer says which it has.
    score_is_estimate: bool = False
    ends_at: datetime | None = None
    #: What a human would have to change for this campaign to move, when the
    #: gate that parked it knew (SPEC 17). Drives both a headline on the card
    #: and which buttons the card gets.
    remedy: Remedy | None = None
    #: The brief's own sentences that the parser could not map onto the schema,
    #: verbatim. Empty is the ordinary case and means the spec covers the whole
    #: brief - it does not mean the brief was simple.
    #:
    #: Verbatim, and that is the point: the count of them is already on the
    #: card in ``state_reason``, and a count is what the operator was being
    #: asked to approve before this field existed. These are obligations - a
    #: link in a bio, an overlay, a pinned comment the payout depends on - and
    #: releasing them is a claim to have read them.
    unparsed_clauses: tuple[str, ...] = ()

    def days_left(self, now: datetime) -> int | None:
        """Whole days until the campaign window closes, floor zero.

        ``None`` when no end date was ever parsed - which is not "no deadline",
        it is "we do not know", and the renderer says so.
        """
        if self.ends_at is None:
            return None
        return max((self.ends_at - now).days, 0)


@dataclass(frozen=True, slots=True)
class BoardRow:
    """One campaign as a board shows it: the decision, and the terms behind it.

    A :class:`CampaignView` plus what a person scanning a list needs before
    they open anything - where it came from, what it pays, on which platforms,
    and whether anybody has read the brief yet. The view is *held* rather than
    inherited from, so every rule already written about a campaign card keeps
    working against ``row.view`` unchanged and there is one definition of what
    a campaign is, not two that drift.

    **Every commercial field is nullable and means it.** ``rate`` is ``None``
    when the brief quantified nothing, which is the single best reason to skip
    a campaign; printing ``0.00`` there would invert that. ``parsed`` is False
    when nobody has paid to read the brief at all - a different situation from
    a brief that was read and understood nothing, and the board says which.
    """

    view: CampaignView
    #: "ContentRewards", not "listing:contentrewards.com".
    site_name: str
    source: str
    discovered_at: datetime
    #: When this campaign's state last changed, falling back to
    #: ``discovered_at`` for one that has never moved - the same fallback
    #: ``BoardStore.page`` already sorts by. ``None`` only in a test fixture
    #: that never set it.
    last_update: datetime | None = None
    #: False when no ``RulesSpec`` exists - nobody has read this brief.
    parsed: bool = False
    summary: str | None = None
    niches: tuple[str, ...] = ()
    rate: Decimal | None = None
    currency: str = "USD"
    payout_model: str = "UNKNOWN"
    #: Total pool across all creators, when the brief stated one.
    pool_total: Decimal | None = None
    #: Views below which this campaign pays nothing.
    minimum_views: int | None = None
    platforms: tuple[str, ...] = ()
    #: ``(platform, rate)`` where the brief pays differently per platform,
    #: which is the normal shape of a clipping campaign. Empty when it states
    #: one rate for everything.
    platform_rates: tuple[tuple[str, Decimal], ...] = ()
    #: True when the spec is too incomplete to act on automatically.
    needs_review: bool = False
    #: What the listing claimed, in the site's own words, in the site's own
    #: order. Strings, never numbers, and read by nothing that decides.
    listing_facts: tuple[tuple[str, str], ...] = ()
    #: ``(label, url)`` for the footage and the rules the campaign's own page
    #: links to - a Drive folder, usually. Read by nothing that decides, and
    #: never fetched: consent is recorded per host, and permission to read a
    #: clipping site is not permission to read somebody's Drive. It is here so
    #: the operator can open it, because a campaign approved without it is one
    #: they cannot start.
    materials: tuple[tuple[str, str], ...] = ()
    #: SCORE, CONFIDENCE, RULE COVERAGE and what vetoes them, or ``None``.
    #:
    #: **Three numbers and not one, and the board must keep them apart.** 79/85
    #: at full coverage and 73/73 at zero coverage are two different situations
    #: and a single figure cannot say both - the first is a campaign worth doing
    #: and the second is a campaign we have not read the rules of. The operator
    #: asked for that distinction to be *extrêmement claire* on screen.
    #:
    #: ``None`` for a campaign with no spec on file, which is the same absence
    #: ``score`` reports and for the same reason: there is nothing to judge, and
    #: a card full of anchors would read as a judgement rather than as "nobody
    #: has looked". Also ``None`` when the scoring layer is not importable on
    #: this machine, the posture ``score_is_estimate`` already takes - a board
    #: without it reads exactly as it did before.
    decision: ScoreCard | None = None

    @property
    def campaign_id(self) -> uuid.UUID:
        return self.view.campaign_id

    @property
    def title(self) -> str:
        return self.view.title

    @property
    def state(self) -> str:
        return self.view.state


@dataclass(frozen=True, slots=True)
class BoardPage:
    """One screenful of the board, and how much of it there is.

    The total is counted against the filter rather than taken from the rows,
    for the reason :class:`ClipPage` counts its own: a number read off a capped
    page says "60" for ever, and an operator reading it would think the backlog
    was a screenful when it is four.
    """

    rows: tuple[BoardRow, ...] = ()
    total: int = 0
    offset: int = 0
    bucket: str = "all"
    search: str | None = None
    #: How many campaigns each bucket holds, counted at the same instant.
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def next_offset(self) -> int | None:
        seen = self.offset + len(self.rows)
        return seen if seen < self.total else None


@dataclass(frozen=True, slots=True)
class BoardPulse:
    """Whether the board has changed, in the fewest values that can say so.

    **Not a small BoardPage.** A page is sixty rows, each one a spec, a score
    and a rules lookup; this is two aggregates and a group-by, and it exists to
    be asked every twenty seconds by an open tab so that a campaign a sweep
    found appears without anybody pressing anything. Answering that question
    with a page would mean pricing sixty campaigns to find out whether a
    sixty-first arrived.

    ``fingerprint`` is the whole comparison, and it is a property here rather
    than a string each caller assembles: the page bakes one in at render time
    and the polling endpoint returns another, and the day those two are built
    differently is the day the board either reloads for ever or never reloads
    again.
    """

    #: Campaigns per bucket, the same counts a page carries.
    counts: Mapping[str, int] = field(default_factory=dict)
    #: The most recent campaign to arrive, or ``None`` on an empty board.
    newest_discovery: datetime | None = None
    #: The most recent state change on any campaign, which is what moves a
    #: campaign between buckets. Separate from the above because discovery and
    #: progress are the two different things an operator is waiting on.
    latest_change: datetime | None = None

    @property
    def fingerprint(self) -> str:
        """A value that differs whenever the board would look different.

        Deliberately built from *both* timestamps and the counts. A count alone
        misses a campaign that was read and re-parked - same bucket, same total,
        new rate on the row - and a timestamp alone misses a campaign deleted or
        retired out of the view.
        """
        return "|".join(
            (
                str(self.counts.get("all", 0)),
                str(self.counts.get("open", 0)),
                str(self.counts.get("waiting", 0)),
                str(self.counts.get("unread", 0)),
                "" if self.newest_discovery is None else self.newest_discovery.isoformat(),
                "" if self.latest_change is None else self.latest_change.isoformat(),
            )
        )


@dataclass(frozen=True, slots=True)
class ClipPage:
    """One screenful of the clip queue, and how much of it there is.

    **The total is the whole reason this is not a list.** The queue is capped -
    a card carries a video, and an uncapped one is a way to send ninety-nine
    files to a phone on a train - and until this existed the summary counted
    the clips it had just sent. With ninety-nine waiting it said "5 clip(s)
    waiting to be watched", which is not a rounding error: it is the operator
    being told the backlog is a fifth of a day's work when it is two days of
    it, by a number that looks measured.
    """

    views: list[ClipView]
    #: Every clip in the state, not the ones on this page.
    total: int
    #: How many were skipped to reach this page.
    offset: int

    @property
    def next_offset(self) -> int | None:
        """Where the following page starts, or ``None`` at the end of the queue."""
        seen = self.offset + len(self.views)
        return seen if seen < self.total else None


@dataclass(frozen=True, slots=True)
class ClipView:
    """One clip, as much of it as an operator needs to approve or reject.

    Everything here is measured rather than planned. QC has already compared
    the file against the plan by the time a clip reaches review, so the frame
    and the duration on this view are the *file's* - what the operator is about
    to watch, not what was asked for. A card showing the plan's numbers beside
    a video that does not match them would be worse than showing none.
    """

    clip_id: uuid.UUID
    state: str
    content_type: str
    #: ``name vN``, or ``None`` when the template row has since been deleted.
    template: str | None = None
    duration_s: float | None = None
    width: int | None = None
    height: int | None = None
    size_bytes: int | None = None
    #: The campaign this clip is for, for context. A clip cut from an asset
    #: that belongs to no campaign is legitimate, and shows nothing here.
    campaign_title: str | None = None
    #: Why the clip is where it is - for a clip at review, what QC concluded.
    state_reason: str | None = None
    #: True when a fetchable URL for the file was produced. False means the
    #: card carries no video, and says so rather than implying one is above it.
    has_video: bool = False
    #: The line burned over the clip's opening seconds, when there is one. The
    #: exception to this view's "everything is measured" rule, and deliberately:
    #: it is the one thing on the card the operator can judge *before* watching,
    #: and the words are what a scrolling viewer decides on.
    hook_card: str | None = None
    #: **What the edit did to the footage**, in a line each - see
    #: :func:`edit_notes_of`. The clip card carried the file's size and shape
    #: and nothing at all about how it was made, so an operator approving a
    #: montage could not tell that silence had been cut out of the middle of a
    #: sentence, or that the crop had moved. Both are visible in the video and
    #: were visible nowhere else, which is the shape of defect this project has
    #: met four times: on file, never shown.
    edit_notes: tuple[str, ...] = ()
    #: What QC's originality check concluded (``qc_report["originality"]``), or
    #: ``None`` for a clip checked before the check existed. Approval refuses
    #: both a failed verdict and a missing one, so neither gets an Approve
    #: button: a press that queues a refusal looks like a dead button.
    originality: dict[str, Any] | None = None

    @property
    def original(self) -> bool:
        return bool(self.originality and self.originality.get("passed"))

    @property
    def originality_says(self) -> str:
        """One sentence for the card: why this clip can or cannot be approved."""
        if self.originality is None:
            return (
                "Never checked for originality (rendered before the check existed), "
                "so it cannot be approved. Reject it and render a new edit."
            )
        if self.original:
            return (
                f"Original enough to approve: {self.originality.get('passages')} passages, "
                f"the longest {self.originality.get('longest_s')}s."
            )
        failures = "; ".join(str(f) for f in self.originality.get("failures") or ())
        return (
            "Cannot be approved: TikTok strikes this as unoriginal content - "
            f"{failures}. Reject it and render a new edit."
        )

    @property
    def frame(self) -> str | None:
        """``1080x1920``, or ``None`` when either dimension is unmeasured.

        Both or neither: half a frame size is not a frame size, and printing
        ``1080x?`` invites the reader to supply the other half themselves.
        """
        if self.width is None or self.height is None:
            return None
        return f"{self.width}x{self.height}"


@dataclass(frozen=True, slots=True)
class AccountView:
    """One publishing channel, as much as an operator needs to see on a phone.

    ``unestablished`` is the field this exists for. An unknown metric is not a
    zero: a brief that tests followers rejects an account whose follower count
    nobody has typed in (SPEC 17), so "what is still missing" is the difference
    between a channel that can satisfy a campaign and one that cannot, and it
    belongs on the card rather than behind a second command.
    """

    account_id: uuid.UUID
    platform: str
    handle: str
    health: str
    allocatable: bool
    #: Labels of the things eligibility can test and this account has not
    #: established. Empty means every testable field is filled in.
    unestablished: tuple[str, ...] = ()
    followers: int | None = None
    niches: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return f"{self.platform}:{self.handle}"


@dataclass(frozen=True, slots=True)
class ChannelChoice:
    """One channel, and whether this campaign's brief will accept a post from it.

    Two fields rather than one filtered list, because a channel that cannot
    serve a campaign is not the same as a channel that does not exist. The
    operator looking at a card with one button needs to know whether the other
    three channels are missing, unhealthy, or simply wrong for this brief - and
    only the last of those is answered here.
    """

    account: AccountView
    #: The brief requirement this channel fails, in the gate's own words.
    #: ``None`` means it fits, and only a fitting channel is offered a button.
    refusal: str | None = None

    @property
    def offered(self) -> bool:
        return self.refusal is None


@dataclass(frozen=True, slots=True)
class PostView:
    """One publication attempt, as much as an operator needs on a phone.

    Two fields carry the whole of what M7 insists on. ``last_views`` is
    ``None`` when nothing has ever been observed, and that is **not zero** - a
    post nobody has looked at is unmeasured, and a card that printed "0 views"
    would be CROS asserting a number it does not have. ``published_at`` is
    likewise ``None`` until a human confirms the post is live, because until
    then nothing is.
    """

    post_id: uuid.UUID
    state: str
    platform: str
    #: ``platform:handle`` of the channel this was prepared for.
    account_label: str
    clip_id: uuid.UUID
    campaign_title: str | None = None
    url: str | None = None
    caption: str | None = None
    published_at: datetime | None = None
    state_reason: str | None = None
    #: The most recent observation, and when it was taken. Both or neither.
    last_views: int | None = None
    last_observed_at: datetime | None = None
    #: How many observations exist at all. Zero is the honest answer for a
    #: post that has been live a week and never been looked at, and it is the
    #: number that tells an operator this card is the job.
    observations: int = 0
    #: Who the platform last said could watch it, lower-cased as the platform
    #: words it. ``None`` means no source has reported an audience, which is
    #: not the same as public.
    visibility: str | None = None

    @property
    def reachable(self) -> bool | None:
        """Whether anybody but the owner could open it, or ``None`` if unknown.

        Three-valued on purpose. A card that turned "nobody has reported an
        audience" into "it is fine" would be the same silent optimism that let
        a private post sit in the history for three days.
        """
        if self.visibility is None:
            return None
        return PostVisibility(self.visibility.upper()).reachable

    def age_days(self, now: datetime) -> int | None:
        """Whole days since it went live, or ``None`` if it has not."""
        if self.published_at is None:
            return None
        return max((now - self.published_at).days, 0)

    def measured_days_ago(self, now: datetime) -> int | None:
        if self.last_observed_at is None:
            return None
        return max((now - self.last_observed_at).days, 0)


@dataclass(frozen=True, slots=True)
class MarketReadingView:
    """A reading of a campaign's listing page, and what it changed.

    Carries three things because the operator asked one question and needs
    three answers: what was written down, what the page's numbers mean on their
    own, and what the campaign is worth now that scoring can see them. A card
    that reported only the first would be a receipt, and a receipt is exactly
    the acknowledgement that makes somebody stop typing the numbers in.
    """

    campaign_id: uuid.UUID
    title: str
    snapshot: MarketSnapshot
    verdict: MarketVerdict
    #: The floor the assessment judged against - the hardest of the page's, the
    #: brief's, and anything the operator typed. Shown because a verdict about
    #: an unstated threshold is a verdict nobody can check.
    floor: int | None
    #: ``None`` when the campaign has no rules on file yet, which is normal for
    #: one recorded before it was parsed. Not an error and not a zero.
    score: CampaignScore | None = None
    #: What the walk did after the numbers landed, when it did anything.
    moved_to: str | None = None


@dataclass(frozen=True, slots=True)
class StatusView:
    """The system at a glance."""

    kill_switch: KillSwitchState
    #: Campaign state -> how many are in it. Only non-zero states appear.
    counts: dict[str, int]
    #: Campaigns waiting on a human, by state. A subset of ``counts``.
    awaiting_human: dict[str, int]
    generated_at: datetime

    @property
    def total(self) -> int:
        return sum(self.counts.values())


@dataclass(frozen=True, slots=True)
class IngressStanding:
    """One way in: whether anything polls it, and how its last poll went.

    A presentation shape rather than the stored one, because the two answer
    different questions. The stored row says how the last poll went. What an
    operator opening this card needs is that *and* whether anything is going to
    poll it again - "the last attempt failed" and "nothing has attempted since,
    because nothing is scheduled to" are one sentence on a phone and two
    different places in the system.
    """

    source_id: str
    #: Something on a timer polls this. False is not a fault: manual-only
    #: ingestion is a state the operator chooses, and the card says so plainly
    #: rather than leaving an old failure looking live.
    watched: bool
    ok: bool
    last_ok: datetime | None = None
    failing_since: datetime | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class SourcesView:
    """What CROS may read automatically, as of one moment.

    ``today`` is carried rather than looked up when the card is rendered, for
    the reason every other view in this module carries its clock: whether a
    grant has expired is a fact about a moment, and a card that decided it at
    render time would answer a different question from the one the service was
    asked.
    """

    grants: tuple[FetchGrant, ...]
    #: The listing URLs actually swept - the active ones. A retired plan is on
    #: file and is not read, and a card that showed it would suggest otherwise.
    listings: tuple[str, ...]
    today: date
    #: How each way in is doing. **This card is where /broken sends an operator
    #: whose ingress has failed**, and until 2026-09-12 it could not answer:
    #: it showed the written consents, which are about reading *other people's*
    #: pages, and said nothing about the folder and the mailbox that carry
    #: almost every brief. The digest named a fault and the card it pointed at
    #: did not mention it.
    ingresses: tuple[IngressStanding, ...] = ()


# =============================================================================
# What an edit did, read back off the plan
# =============================================================================


def edit_notes_of(render_plan: object, assembled_from: object = None) -> tuple[str, ...]:
    """The handful of lines that say how a clip was cut.

    Read off the stored plan rather than recomputed, because the plan is what
    actually ran: a template edited since, or a policy bumped since, would make
    a recomputed answer a description of a clip nobody rendered.

    **Only what a viewer could notice.** Not the encode settings, not the frame
    size - the card already carries those and they are the file rather than the
    edit. What is here is the four things that changed the *footage*: how many
    pieces it was cut from, how much silence came out of it, whether the
    captions follow the voice, and whether the crop moved. Each one is something
    the operator is about to watch and would otherwise have to guess at.

    Silently returns nothing for a plan that is missing, refused or unreadable.
    A clip card that cannot describe the edit is still a card worth sending; one
    that raises while formatting is a decision nobody gets to make.

    Both arguments are typed ``object`` rather than as the dictionaries they
    usually are, and that is the honest type: they are JSONB columns, written by
    versions of this code that no longer exist and readable only by checking.
    Declaring the shape here would let the checker prove guards unnecessary that
    are the entire point of the function.
    """
    if not isinstance(render_plan, dict):
        return ()
    plan_document: dict[str, Any] = render_plan
    plan = plan_document.get("plan")
    if not isinstance(plan, dict):
        return ()
    ops = plan.get("ops")
    ops = ops if isinstance(ops, list) else []
    cuts = plan.get("cuts")
    cuts = cuts if isinstance(cuts, list) else []

    notes: list[str] = []

    assemble = next(
        (op for op in ops if isinstance(op, dict) and op.get("kind") == "assemble"), None
    )
    if assemble is not None:
        sources = len({str(cut.get("source_storage_key")) for cut in cuts if isinstance(cut, dict)})
        notes.append(
            f"Cut from {len(cuts)} pieces across {_count(sources, 'source')}; "
            "every join is audible."
        )

    trimmed, mid_sentence = _silence_removed(assembled_from)
    if trimmed:
        where = "" if not mid_sentence else f", {mid_sentence} of them mid-sentence"
        notes.append(f"{trimmed}s of silence removed{where}.")

    captions = next(
        (op for op in ops if isinstance(op, dict) and op.get("kind") == "burn_captions"), None
    )
    if captions is not None and str(captions.get("style", "STATIC")) == "WORD":
        notes.append("Captions follow the spoken word.")

    moving = [
        cut
        for cut in cuts
        if isinstance(cut, dict) and isinstance(cut.get("crop_path"), list) and cut["crop_path"]
    ]
    if moving:
        # Counted in moves rather than in keyframes: a move is two points, and
        # "4 points" is a number about the file format rather than about the
        # picture. Points with no move in them are a crop placed off-centre and
        # held there, which is worth saying and is not a move.
        moves = sum(max(0, len(cut["crop_path"]) - 1) // 2 for cut in moving)
        held = "and holds there" if not moves else f"and moves {_times(moves)}"
        notes.append(f"The crop is placed where the picture is, {held}.")

    notes.extend(_adjustments(plan_document))
    return tuple(notes)


def _count(number: int, noun: str) -> str:
    """``1 source`` / ``2 sources``. English, not ``source(s)``.

    Worth the four lines. These notes sit above the video on a phone, and every
    ``(s)`` on a card is the reader being asked to do the agreement themselves -
    on a card whose whole job is to be read in one glance before a decision.
    """
    return f"{number} {noun}" if number == 1 else f"{number} {noun}s"


def _times(number: int) -> str:
    return {1: "once", 2: "twice"}.get(number, f"{number} times")


def _silence_removed(assembled_from: object) -> tuple[str, int]:
    """How much dead air came off the cuts, and how much of it was internal.

    Both from the clip row rather than the plan: the plan holds the spans that
    were rendered, and "how much shorter than the footage this is" only exists
    beside the decision that made them.
    """
    if not isinstance(assembled_from, list):
        return "", 0
    total = 0.0
    mid_sentence = 0
    for piece in assembled_from:
        if not isinstance(piece, dict):
            continue
        try:
            total += float(str(piece.get("trimmed_s", "0")))
        except ValueError:
            continue
        spans = piece.get("spans")
        if isinstance(spans, list) and len(spans) > 1:
            mid_sentence += len(spans) - 1
    return (f"{total:.1f}" if total >= 0.05 else ""), mid_sentence


#: Adjustments the lines above already state, in their own words and from their
#: own source. Listed rather than deduplicated by text, because the two are
#: *not* duplicates in the strict sense - the factor counts what the plan did to
#: the spans and the note counts what the decision took out of the footage - and
#: a card printing both invites the reader to reconcile two numbers about one
#: thing. The note is the one kept: it is the seconds, which is what a viewer
#: experiences, rather than the count of edits, which is what the renderer did.
_ALREADY_SAID: frozenset[str] = frozenset(
    {"pauses_removed_inside_pieces", "assembled_from_pieces", "crop_follows_picture"}
)


def _adjustments(render_plan: dict[str, Any]) -> list[str]:
    """The plan's adjustments, which are the things the operator can fix.

    Adjustments only - not disclosures. A disclosure is CROS saying what it did;
    an adjustment is CROS saying the clip is not the one the template asked for,
    which is the half that names an action. Showing both would make the card a
    log, and a card nobody reads to the end is a card that hides its own last
    line.
    """
    factors = render_plan.get("factors")
    if not isinstance(factors, list):
        return []
    return [
        str(factor.get("label"))
        for factor in factors
        if isinstance(factor, dict)
        and factor.get("impact") == "ADJUSTMENT"
        and factor.get("label")
        and factor.get("code") not in _ALREADY_SAID
    ]
