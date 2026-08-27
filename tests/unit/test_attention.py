"""What is waiting, and whether saying so again is worth a message.

The rule these hold down is not the counting - that is arithmetic - but the
two ways this feature can fail as a *notification*: by repeating itself until
the operator mutes it, and by falling silent on a backlog nobody has touched.
Both are decided by the fingerprint, and both are here.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from cros.core.attention import NOTHING_WAITING, Bucket, Waiting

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
