"""What is waiting, and whether saying so again is worth a message.

The rule these hold down is not the counting - that is arithmetic - but the
two ways this feature can fail as a *notification*: by repeating itself until
the operator mutes it, and by falling silent on a backlog nobody has touched.
Both are decided by the fingerprint, and both are here.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from cros.core.attention import (
    ALL_QUIET,
    NOTHING_BROKEN,
    NOTHING_WAITING,
    Attention,
    Broken,
    Bucket,
    Waiting,
)

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 27, 18, 0, tzinfo=UTC)


class TestABucket:
    def test_an_empty_bucket_has_no_oldest_member(self) -> None:
        assert Bucket().days_waiting(NOW) is None

    def test_a_count_without_a_moment_is_refused(self) -> None:
        """The two fields answer one question between them. A count with no
        moment would print "18 clips waiting (oldest None)"."""
        with pytest.raises(ValueError, match="exactly when"):
            Bucket(count=3)

    def test_a_moment_without_a_count_is_refused(self) -> None:
        with pytest.raises(ValueError, match="exactly when"):
            Bucket(since=NOW)

    def test_days_are_whole_and_never_negative(self) -> None:
        assert Bucket(count=1, since=NOW - timedelta(hours=47)).days_waiting(NOW) == 1
        # A clock that disagrees with the database is not a reason to report
        # that something has been waiting for minus one day.
        assert Bucket(count=1, since=NOW + timedelta(hours=5)).days_waiting(NOW) == 0


class TestWhatIsWaiting:
    def test_nothing_waiting_is_quiet(self) -> None:
        assert NOTHING_WAITING.is_quiet
        assert NOTHING_WAITING.total == 0

    def test_the_total_is_every_bucket(self) -> None:
        waiting = Waiting(
            clips=Bucket(count=18, since=NOW - timedelta(days=2)),
            unreachable=Bucket(count=1, since=NOW - timedelta(days=2)),
        )

        assert waiting.total == 19
        assert not waiting.is_quiet


class TestSayingItTwice:
    def _backlog(self, *, clips: int, waited: timedelta) -> Waiting:
        return Waiting(clips=Bucket(count=clips, since=NOW - waited))

    def test_the_same_backlog_is_the_same_message(self) -> None:
        """Which is the whole point: an identical digest is dropped, because a
        reminder that arrives every morning saying the same thing is a reminder
        that gets muted - and a muted channel is worse than no channel, since
        the operator believes they would have been told."""
        first = self._backlog(clips=18, waited=timedelta(days=2))
        again = self._backlog(clips=18, waited=timedelta(days=2, hours=3))

        assert first.fingerprint(NOW) == again.fingerprint(NOW)

    def test_a_backlog_nobody_touches_still_changes_once_a_day(self) -> None:
        """What stops "never repeat" turning into "said once, then silence".
        The reminder escalates by itself, at most daily, without ever repeating
        a sentence."""
        backlog = self._backlog(clips=18, waited=timedelta(days=2))

        assert backlog.fingerprint(NOW) != backlog.fingerprint(NOW + timedelta(days=1))

    def test_one_clip_more_is_a_different_message(self) -> None:
        assert self._backlog(clips=18, waited=timedelta(days=2)).fingerprint(NOW) != self._backlog(
            clips=19, waited=timedelta(days=2)
        ).fingerprint(NOW)

    def test_a_different_bucket_is_a_different_message(self) -> None:
        """Eighteen clips and eighteen campaigns are not the same news, and a
        fingerprint over the total alone would say they were."""
        clips = Waiting(clips=Bucket(count=1, since=NOW))
        campaigns = Waiting(campaigns=Bucket(count=1, since=NOW))

        assert clips.fingerprint(NOW) != campaigns.fingerprint(NOW)


class TestBroken:
    """Faults, which are the half that had no card at all until 2026-09-07.

    Everything here guards one property: a failure must be *countable*, so it
    can reach the digest, and must not be confused with a decision, so the
    operator can tell "four things need me" from "four things are broken".
    """

    def test_nothing_broken_is_quiet(self) -> None:
        assert NOTHING_BROKEN.is_quiet
        assert NOTHING_BROKEN.total == 0

    def test_quiet_is_not_the_same_as_successful(self) -> None:
        """A system that has done nothing has broken nothing, and the digest
        must not read that as an all-clear about work that never ran."""
        assert Broken().is_quiet
        assert Waiting().is_quiet
        assert Attention().is_quiet

    def test_every_kind_of_fault_is_counted(self) -> None:
        """Seven buckets, and a total over all of them. A fault in a bucket
        nobody summed would be a fault nobody was told about - which is the
        exact defect this class exists to close."""
        broken = Broken(
            sources=Bucket(count=1, since=NOW),
            assets=Bucket(count=2, since=NOW),
            clips=Bucket(count=3, since=NOW),
            posts=Bucket(count=4, since=NOW),
            submissions=Bucket(count=5, since=NOW),
            payouts=Bucket(count=6, since=NOW),
            accounts=Bucket(count=7, since=NOW),
        )

        assert len(broken.buckets) == 7
        assert broken.total == 28
        assert not broken.is_quiet

    def test_a_dead_way_in_is_a_fault_like_any_other(self) -> None:
        """The one bucket that counts an absence rather than rows. A source
        that has stopped letting anything through produces no rows at all, so
        without this the digest reads "nothing has failed" while the system
        takes nothing in."""
        broken = Broken(sources=Bucket(count=1, since=NOW))

        assert not broken.is_quiet
        assert broken.total == 1
        assert broken.buckets[0][0] == "sources"

    def test_a_new_fault_is_a_new_message(self) -> None:
        one = Broken(clips=Bucket(count=1, since=NOW))
        two = Broken(clips=Bucket(count=2, since=NOW))

        assert one.fingerprint(NOW) != two.fingerprint(NOW)

    def test_a_fault_nobody_deals_with_escalates_daily(self) -> None:
        """The same rule as the waiting card, and it matters more here: these
        states are terminal, so without the day count an unresolved failure
        would be named once and then never again."""
        stuck = Broken(clips=Bucket(count=1, since=NOW))

        assert stuck.fingerprint(NOW) != stuck.fingerprint(NOW + timedelta(days=1))

    def test_a_different_kind_of_fault_is_a_different_message(self) -> None:
        """One failed asset and one failed payout are not the same news, and a
        fingerprint over the total alone would say they were."""
        asset = Broken(assets=Bucket(count=1, since=NOW))
        payout = Broken(payouts=Bucket(count=1, since=NOW))

        assert asset.fingerprint(NOW) != payout.fingerprint(NOW)


class TestAttention:
    """The pair, and the one thing that must be true of the pair: a change in
    either half changes the message, because one message carries both."""

    def test_all_quiet_is_quiet_in_both_halves(self) -> None:
        assert ALL_QUIET.is_quiet
        assert ALL_QUIET.total == 0
        assert ALL_QUIET.waiting == NOTHING_WAITING
        assert ALL_QUIET.broken == NOTHING_BROKEN

    def test_the_total_is_both_halves(self) -> None:
        attention = Attention(
            waiting=Waiting(clips=Bucket(count=4, since=NOW)),
            broken=Broken(posts=Bucket(count=3, since=NOW)),
        )

        assert attention.total == 7

    def test_a_fault_alone_is_not_quiet(self) -> None:
        """The defect this closes, stated as a test: with nothing waiting and a
        post the platform refused, the old digest said "nothing is waiting for
        you" and sent nothing. That sentence was true and the system was
        broken."""
        attention = Attention(broken=Broken(posts=Bucket(count=1, since=NOW)))

        assert attention.waiting.is_quiet
        assert not attention.is_quiet

    def test_a_change_in_either_half_changes_the_message(self) -> None:
        base = Attention(
            waiting=Waiting(clips=Bucket(count=1, since=NOW)),
            broken=Broken(posts=Bucket(count=1, since=NOW)),
        )
        more_waiting = Attention(
            waiting=Waiting(clips=Bucket(count=2, since=NOW)),
            broken=Broken(posts=Bucket(count=1, since=NOW)),
        )
        more_broken = Attention(
            waiting=Waiting(clips=Bucket(count=1, since=NOW)),
            broken=Broken(posts=Bucket(count=2, since=NOW)),
        )

        assert base.fingerprint(NOW) != more_waiting.fingerprint(NOW)
        assert base.fingerprint(NOW) != more_broken.fingerprint(NOW)
        assert more_waiting.fingerprint(NOW) != more_broken.fingerprint(NOW)

    def test_the_same_state_is_the_same_message(self) -> None:
        """Otherwise the digest repeats itself, which is how it gets muted."""
        first = Attention(
            waiting=Waiting(clips=Bucket(count=1, since=NOW)),
            broken=Broken(posts=Bucket(count=1, since=NOW)),
        )
        again = Attention(
            waiting=Waiting(clips=Bucket(count=1, since=NOW + timedelta(hours=3))),
            broken=Broken(posts=Bucket(count=1, since=NOW + timedelta(hours=3))),
        )

        assert first.fingerprint(NOW) == again.fingerprint(NOW)


class TestDroppingTheQueues:
    """Who filled the queue decides whether it is news.

    The digest was written for a system that finds its own campaigns, where a
    hundred waiting decisions is the machine working. Once the operator hands
    the campaigns over, that same hundred is a backlog they already know
    about, recited every time it grows by one.
    """

    def test_the_queues_are_dropped(self) -> None:
        attention = Attention(
            waiting=Waiting(
                clips=Bucket(count=23, since=NOW), campaigns=Bucket(count=103, since=NOW)
            ),
            broken=Broken(posts=Bucket(count=1, since=NOW)),
        )

        assert attention.faults_only().waiting.is_quiet

    def test_the_faults_are_kept(self) -> None:
        broken = Broken(posts=Bucket(count=3, since=NOW))
        attention = Attention(waiting=Waiting(clips=Bucket(count=9, since=NOW)), broken=broken)

        assert attention.faults_only().broken == broken

    def test_a_backlog_growing_by_one_is_no_longer_news(self) -> None:
        """The half that matters: the fingerprint stops moving with the queue,
        so nothing wakes the operator for a decision they are postponing."""
        before = Attention(
            waiting=Waiting(campaigns=Bucket(count=102, since=NOW)),
            broken=Broken(posts=Bucket(count=1, since=NOW)),
        )
        after = Attention(
            waiting=Waiting(campaigns=Bucket(count=103, since=NOW)),
            broken=Broken(posts=Bucket(count=1, since=NOW)),
        )

        assert before.fingerprint(NOW) != after.fingerprint(NOW)
        assert before.faults_only().fingerprint(NOW) == after.faults_only().fingerprint(NOW)

    def test_a_new_fault_is_still_news(self) -> None:
        quiet = Attention(
            waiting=Waiting(campaigns=Bucket(count=103, since=NOW)),
            broken=Broken(),
        )
        broke = Attention(
            waiting=Waiting(campaigns=Bucket(count=103, since=NOW)),
            broken=Broken(posts=Bucket(count=1, since=NOW)),
        )

        assert quiet.faults_only().fingerprint(NOW) != broke.faults_only().fingerprint(NOW)

    def test_a_queue_alone_is_quiet(self) -> None:
        """Nothing to interrupt anybody about."""
        attention = Attention(waiting=Waiting(campaigns=Bucket(count=103, since=NOW)))

        assert attention.faults_only().is_quiet

    def test_running_out_of_money_survives(self) -> None:
        """A queue never stops the machine. An empty provider does."""
        attention = Attention(waiting=Waiting(campaigns=Bucket(count=103, since=NOW)))

        assert attention.faults_only().runway == attention.runway
