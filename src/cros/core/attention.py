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

Nothing here decides anything or ranks anything. It counts, and it says what
the counts are.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime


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


NOTHING_WAITING: Waiting = Waiting()

__all__ = ["NOTHING_WAITING", "Bucket", "Waiting"]
