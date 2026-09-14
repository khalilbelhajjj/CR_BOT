"""Whether the ways in are still open, against a real database.

The fault this records is the only one CROS counts that is an *absence*.
Everything else - a clip that failed QC, a payout that never arrived - is a row
somebody can go and look at. A campaign source that has stopped working
produces no rows at all, and an empty campaigns table is indistinguishable from
a quiet week.

Found on 2026-09-07, on the first poll after the registry was taught to hold
both sources: Google had been refusing the Drive refresh token for an unknown
number of days, and nothing anywhere said so.

What these hold down is the *age* of an outage. A source polled every ten
minutes must not look like it broke ten minutes ago, forever - that is the same
muting problem the digest's fingerprint exists to avoid, wearing a different
hat.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from cros.core.clock import FrozenClock
from cros.infrastructure.postgres.attention import AttentionStore
from cros.infrastructure.postgres.discovery_health import DiscoveryHealthStore

pytestmark = pytest.mark.integration

NOW = datetime(2026, 9, 7, 12, 0, tzinfo=UTC)


def _store(at: datetime = NOW) -> DiscoveryHealthStore:
    return DiscoveryHealthStore(clock=FrozenClock(at))


class TestRecording:
    def test_a_working_source_is_not_a_fault(self, db_session: Session) -> None:
        store = _store()
        store.record(db_session, "mailbox", ok=True)

        assert store.failing(db_session) == ()
        assert store.bucket(db_session).count == 0

    def test_a_refused_credential_becomes_a_counted_fault(self, db_session: Session) -> None:
        store = _store()
        store.record(db_session, "drive", ok=False, error="Google refused the refresh token")

        failing = store.failing(db_session)

        assert [health.source_id for health in failing] == ["drive"]
        assert failing[0].error is not None
        assert "refresh token" in failing[0].error
        assert store.bucket(db_session).count == 1

    def test_one_source_down_does_not_hide_the_other_being_up(self, db_session: Session) -> None:
        store = _store()
        store.record(db_session, "drive", ok=False, error="boom")
        store.record(db_session, "mailbox", ok=True)

        assert [health.source_id for health in store.failing(db_session)] == ["drive"]
        assert len(store.all(db_session)) == 2


class TestTheAgeOfAnOutage:
    def test_an_outage_keeps_the_moment_it_started(self, db_session: Session) -> None:
        """The property that makes this useful. Polled every ten minutes, a
        source whose ``failing_since`` was rewritten each attempt would report
        a ten-minute-old outage forever, and the digest would never escalate."""
        _store(NOW).record(db_session, "drive", ok=False, error="boom")
        _store(NOW + timedelta(days=3)).record(db_session, "drive", ok=False, error="boom")

        bucket = _store(NOW + timedelta(days=3)).bucket(db_session)

        assert bucket.count == 1
        assert bucket.days_waiting(NOW + timedelta(days=3)) == 3

    def test_recovering_clears_the_outage(self, db_session: Session) -> None:
        store_then = _store(NOW)
        store_then.record(db_session, "drive", ok=False, error="boom")

        store_now = _store(NOW + timedelta(days=3))
        store_now.record(db_session, "drive", ok=True)

        assert store_now.failing(db_session) == ()
        assert store_now.bucket(db_session).count == 0

    def test_a_failure_remembers_when_it_last_worked(self, db_session: Session) -> None:
        """An operator deciding whether to re-authorise wants to know whether
        this broke this morning or in August."""
        _store(NOW - timedelta(days=20)).record(db_session, "drive", ok=True)
        _store(NOW).record(db_session, "drive", ok=False, error="boom")

        failing = _store(NOW).failing(db_session)[0]

        assert failing.last_ok is not None
        assert failing.last_ok.date() == (NOW - timedelta(days=20)).date()
        assert failing.failing_since is not None
        assert failing.failing_since.date() == NOW.date()

    def test_a_breakage_after_a_recovery_starts_a_new_outage(self, db_session: Session) -> None:
        _store(NOW).record(db_session, "drive", ok=False, error="boom")
        _store(NOW + timedelta(days=1)).record(db_session, "drive", ok=True)
        _store(NOW + timedelta(days=2)).record(db_session, "drive", ok=False, error="boom again")

        bucket = _store(NOW + timedelta(days=2)).bucket(db_session)

        assert bucket.days_waiting(NOW + timedelta(days=2)) == 0


class TestForgetting:
    """An ingress nobody is permitted to read any more has no standing.

    Consent withdrawal is a designed action here - the survey in
    ``docs/consent/`` says a grant is wrong from the day a site changes its
    robots.txt - so the sweep that finds nothing permitted has to retire the
    row it wrote last week, or the phone goes on reporting a platform nobody is
    watching.
    """

    def test_forgetting_a_failing_source_clears_the_fault(self, db_session: Session) -> None:
        store = _store()
        store.record(db_session, "listing", ok=False, error="403 from the platform")

        store.forget(db_session, "listing")

        assert store.all(db_session) == ()
        assert store.bucket(db_session).count == 0

    def test_forgetting_is_not_the_same_as_succeeding(self, db_session: Session) -> None:
        """Never polled and polled successfully are different claims, and only
        the first one is being made."""
        store = _store()
        store.record(db_session, "listing", ok=True)

        store.forget(db_session, "listing")

        assert [health.source_id for health in store.all(db_session)] == []

    def test_forgetting_one_source_leaves_the_others_standing(self, db_session: Session) -> None:
        store = _store()
        store.record(db_session, "drive", ok=False, error="boom")
        store.record(db_session, "listing", ok=False, error="consent lapsed")

        store.forget(db_session, "listing")

        assert [health.source_id for health in store.failing(db_session)] == ["drive"]

    def test_forgetting_a_source_never_recorded_is_not_an_error(self, db_session: Session) -> None:
        store = _store()

        store.forget(db_session, "listing")

        assert store.all(db_session) == ()


class TestItReachesTheDigest:
    def test_a_dead_source_is_a_broken_bucket(self, db_session: Session) -> None:
        """The point of the whole thing: a way in that has closed must reach
        the same digest as a clip that failed QC, or the operator who was told
        "nothing has failed" is looking at a system taking nothing in."""
        _store(NOW).record(db_session, "drive", ok=False, error="Google refused the token")

        broken = AttentionStore(clock=FrozenClock(NOW)).broken(db_session)

        assert broken.sources.count == 1
        assert not broken.is_quiet

    def test_a_healthy_source_leaves_the_digest_quiet(self, db_session: Session) -> None:
        _store(NOW).record(db_session, "mailbox", ok=True)

        broken = AttentionStore(clock=FrozenClock(NOW)).broken(db_session)

        assert broken.sources.count == 0


class TestAFaultNobodyIsWatching:
    """A failure on an ingress no timer polls is history, not an alarm.

    Found on 2026-09-12: the Drive row had said "Google refused the refresh
    token" since the 7th, discovery polling was switched off on the 8th, and
    the digest was still counting it as a way in that had stopped working -
    with an age that grew by a day every morning, after the token had been
    reissued and the folder read by hand.
    """

    def test_an_unwatched_failure_is_not_counted(self, db_session: Session) -> None:
        store = _store()
        store.record(db_session, "drive", ok=False, error="Google refused the refresh token")

        assert store.bucket(db_session, watched=frozenset()).count == 0

    def test_the_row_is_kept_so_the_card_can_still_show_it(self, db_session: Session) -> None:
        """Not counted is not deleted. "The last attempt failed and nothing has
        attempted since" is the answer to the operator's next question."""
        store = _store()
        store.record(db_session, "drive", ok=False, error="Google refused the refresh token")

        store.bucket(db_session, watched=frozenset())

        assert [health.source_id for health in store.failing(db_session)] == ["drive"]

    def test_a_watched_failure_is_still_counted(self, db_session: Session) -> None:
        store = _store()
        store.record(db_session, "drive", ok=False, error="Google refused the refresh token")

        assert store.bucket(db_session, watched=frozenset({"drive"})).count == 1

    def test_one_source_off_a_timer_does_not_hide_another_on_one(self, db_session: Session) -> None:
        store = _store()
        store.record(db_session, "drive", ok=False, error="stale")
        store.record(db_session, "email", ok=False, error="mailbox refused the password")

        bucket = store.bucket(db_session, watched=frozenset({"email"}))

        assert bucket.count == 1

    def test_unset_counts_everything(self, db_session: Session) -> None:
        """A caller that does not know what is scheduled over-reports, which is
        the safe direction for a monitor to fail in."""
        store = _store()
        store.record(db_session, "drive", ok=False, error="boom")

        assert store.bucket(db_session).count == 1
