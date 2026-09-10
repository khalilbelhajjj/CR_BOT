"""What is blocked on a person, and whether saying so again is worth a message.

CROS can carry a brief from a folder to a rendered clip without being asked
twice. Every one of those paths ends at a human gate - approve the campaign,
watch the clip, choose the channel, confirm it went up - and until now nothing
told the operator a gate had been reached. Eighteen finished clips sat for a
day and a half while the phone stayed silent, which is the whole "every
decision from a phone" invariant working right up to the moment it matters.

**A nudge that repeats itself is a nudge that gets muted.** So the rule here is
not "every morning" but *when what it would say changes*: the digest carries a
:meth:`Waiting.fingerprint`, the last one sent is kept, and an identical one is
not sent again.

**Waiting time is part of what it says, in whole days.** That is what stops the
rule above turning into silence: a backlog nobody touches still changes once a
day, when "waiting 2 days" becomes "waiting 3 days" - so the reminder escalates
by itself, at most once a day, without ever repeating a sentence. Whole days
rather than hours because an hourly figure would make the fingerprint change
hourly, which is the muting problem wearing a different hat.

**A gate and a fault are not the same kind of news, and they are kept apart.**
:class:`Waiting` counts decisions somebody owes - each has a button. A fault is
a step that ran and did not finish, and nobody is going to press anything on
it. Counting the two together would hand the operator a queue half of which has
no buttons in it, so :class:`Broken` is its own type with its own fingerprint,
and :class:`Attention` is the pair.

Nothing here decides anything or ranks anything. It counts, and it says what
the counts are.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime

from cros.core.economics.runway import Runway


@dataclass(frozen=True, slots=True)
class Bucket:
    """One kind of decision that is waiting, and how long the oldest has waited.

    ``since`` is ``None`` when the count is zero, and never otherwise: an empty
    bucket has no oldest member, and a full one always does.
    """

    count: int = 0
    since: datetime | None = None

    def __post_init__(self) -> None:
        if self.count < 0:
            raise ValueError(f"count must be >= 0, got {self.count}")
        if (self.count == 0) != (self.since is None):
            raise ValueError(
                "a bucket has an oldest member exactly when it has members; "
                f"got count={self.count}, since={self.since!r}"
            )

    def days_waiting(self, now: datetime) -> int | None:
        """Whole days the oldest has been waiting, or ``None`` if nothing is."""
        if self.since is None:
            return None
        return max((now - self.since).days, 0)


@dataclass(frozen=True, slots=True)
class Waiting:
    """Every human gate in the system, counted at one moment.

    The field order is the order the operator meets them in, which is also the
    order they should be cleared in: a campaign nobody approved produces no
    clips, and a clip nobody watched reaches no channel.
    """

    campaigns: Bucket = field(default_factory=Bucket)
    clips: Bucket = field(default_factory=Bucket)
    channels: Bucket = field(default_factory=Bucket)
    uploads: Bucket = field(default_factory=Bucket)
    unreachable: Bucket = field(default_factory=Bucket)
    unmeasured: Bucket = field(default_factory=Bucket)

    @property
    def buckets(self) -> tuple[tuple[str, Bucket], ...]:
        return (
            ("campaigns", self.campaigns),
            ("clips", self.clips),
            ("channels", self.channels),
            ("uploads", self.uploads),
            ("unreachable", self.unreachable),
            ("unmeasured", self.unmeasured),
        )

    @property
    def total(self) -> int:
        return sum(bucket.count for _, bucket in self.buckets)

    @property
    def is_quiet(self) -> bool:
        """Nothing is blocked on a person. Not the same as nothing to do."""
        return self.total == 0

    def fingerprint(self, now: datetime) -> str:
        """What this digest *says*, reduced to a value that can be compared.

        Deliberately built from the same two things the message prints - the
        count and the whole days waited - rather than from the underlying rows.
        Two backlogs that read identically to the operator are the same message,
        whichever eighteen clips they contain, and sending it twice teaches them
        to stop reading it.
        """
        parts = [
            f"{name}:{bucket.count}:{bucket.days_waiting(now)}" for name, bucket in self.buckets
        ]
        return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class Broken:
    """Everything that stopped without reaching a gate.

    Eight things could end a piece of work and appear on no card: a way in
    that has closed, an asset that failed to ingest, a clip that failed QC or
    failed to upload, a post the platform refused, a submission the campaign
    rejected, money that was owed and did not arrive, and a channel withdrawn
    from service. Each is a true, useless, *silent* dead end - which is the
    same sentence this codebase already wrote once about ``NOT_ELIGIBLE``, and
    then fixed for that one state only.

    The field order is how far down the pipeline the work got before it
    stopped, which is also roughly how much it cost to lose - and the first is
    the work that never started at all.

    **A fault does not clear by itself, and this does not pretend otherwise.**
    These are terminal states; nothing moves a ``QC_FAILED`` clip out of
    ``QC_FAILED``. So a backlog stays counted until the rows are dealt with,
    and the digest keeps naming it - once per change, by the same fingerprint
    rule as :class:`Waiting`, so an unresolved backlog escalates daily rather
    than repeating hourly. Acknowledging a fault without resolving it would
    need a column and a button, and hiding one behind a time window would
    reintroduce exactly the silence this class exists to end.
    """

    #: **First, because it is the only one that is an absence.** Every other
    #: bucket counts rows that exist. A campaign source that has stopped
    #: letting anything through produces no rows at all, and an empty
    #: campaigns table looks exactly like a quiet week. Found the hard way on
    #: 2026-09-07: Google had been refusing the Drive refresh token for an
    #: unknown number of days and nothing anywhere said so.
    sources: Bucket = field(default_factory=Bucket)
    assets: Bucket = field(default_factory=Bucket)
    clips: Bucket = field(default_factory=Bucket)
    posts: Bucket = field(default_factory=Bucket)
    submissions: Bucket = field(default_factory=Bucket)
    payouts: Bucket = field(default_factory=Bucket)
    accounts: Bucket = field(default_factory=Bucket)

    @property
    def buckets(self) -> tuple[tuple[str, Bucket], ...]:
        return (
            ("sources", self.sources),
            ("assets", self.assets),
            ("clips", self.clips),
            ("posts", self.posts),
            ("submissions", self.submissions),
            ("payouts", self.payouts),
            ("accounts", self.accounts),
        )

    @property
    def total(self) -> int:
        return sum(bucket.count for _, bucket in self.buckets)

    @property
    def is_quiet(self) -> bool:
        """Nothing has failed. Not the same as everything having succeeded."""
        return self.total == 0

    def fingerprint(self, now: datetime) -> str:
        """What this half of the digest says, reduced to a comparable value."""
        parts = [
            f"{name}:{bucket.count}:{bucket.days_waiting(now)}" for name, bucket in self.buckets
        ]
        return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class Attention:
    """Everything the operator is owed: decisions, faults, and running out.

    One type because one message carries all of it, and one fingerprint because
    the rule that message obeys is "send it when what it would say changes" -
    and what it would say changes when *any* part does. Fingerprints compared
    separately would send three messages about one screen.

    **Runway is here rather than beside it** for exactly that reason. A
    provider a week from empty is not a fault yet and not a decision at a gate,
    but it is the third thing that will stop the machine, and a warning outside
    the fingerprint would either repeat hourly or be swallowed by an unchanged
    backlog.
    """

    waiting: Waiting = field(default_factory=Waiting)
    broken: Broken = field(default_factory=Broken)
    runway: Runway | None = None

    @property
    def top_ups(self) -> int:
        """Providers that need money before they stop working."""
        return len(self.runway.needing_top_up) if self.runway else 0

    @property
    def total(self) -> int:
        return self.waiting.total + self.broken.total + self.top_ups

    @property
    def is_quiet(self) -> bool:
        """Nothing is blocked on a person, nothing has failed, nothing is
        about to run out."""
        return self.waiting.is_quiet and self.broken.is_quiet and not self.top_ups

    def faults_only(self) -> Attention:
        """The same attention with the queues dropped.

        **What a queue is depends on who filled it.** The digest was written
        for a system that finds its own campaigns, where a hundred waiting
        decisions is the machine working. Once the operator is the one handing
        campaigns over, that same hundred is a backlog they already know about,
        recited to them every time it grows by one - and a reminder that is
        mostly noise is a reminder that gets muted, which is worse than none
        because they believe they would have been told.

        Faults and runway survive, because those are the two things that stop
        the machine without anybody choosing to. A queue never stops anything;
        it is a person choosing not to decide yet, which is theirs to do.

        Dropping the queues from the *fingerprint* is the half that matters:
        a backlog growing by one no longer counts as news.
        """
        return Attention(waiting=Waiting(), broken=self.broken, runway=self.runway)

    def fingerprint(self, now: datetime) -> str:
        joined = "|".join(
            (
                self.waiting.fingerprint(now),
                self.broken.fingerprint(now),
                self._runway_part(),
            )
        )
        return hashlib.sha256(joined.encode()).hexdigest()[:32]

    def _runway_part(self) -> str:
        """The runway reduced to what the message would *say* about it.

        Whole days, like everywhere else in this module: an hourly figure would
        change the fingerprint hourly, which is the muting problem the whole
        file exists to avoid. A provider dropping from 6 days to 5 is new
        information and re-sends; the same 5 days an hour later is not.
        """
        if not self.runway:
            return "runway:none"
        return ";".join(
            f"{p.provider}:{p.days_left}:{int(p.is_exhausted)}" for p in self.runway.needing_top_up
        )


NOTHING_WAITING: Waiting = Waiting()
NOTHING_BROKEN: Broken = Broken()
ALL_QUIET: Attention = Attention()

__all__ = [
    "ALL_QUIET",
    "NOTHING_BROKEN",
    "NOTHING_WAITING",
    "Attention",
    "Broken",
    "Bucket",
    "Waiting",
]
