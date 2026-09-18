"""Polling a source into campaigns (SPEC 16.1).

The step itself is small; what it has to get right is what happens when one
message in a mailbox is bad, and what happens to a message nobody has verified.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from cros.core.errors import CrosError, ProviderError
from cros.core.ports.campaign_source import RawCampaign
from cros.infrastructure.workers import discovery_tasks

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_health_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the health record out of these tests, which have no database.

    ``poll_source`` writes down how each source's poll went, in its own
    transaction. That is right in a worker and wrong here: these are unit
    tests, ``CROS_DATABASE_URL`` names a container hostname that does not
    resolve from the host, and the first version of this stubbed nothing - so
    the suite stopped dead at 48% instead of failing. Stubbed rather than
    tolerated, for the same reason ``ingest_campaign`` is.
    """
    monkeypatch.setattr(discovery_tasks, "_record_health", lambda *a, **k: None)


class StubSource:
    def __init__(
        self,
        *campaigns: RawCampaign,
        polls: bool = True,
        source_id: str = "stub",
        raises: Exception | None = None,
    ) -> None:
        self._campaigns = list(campaigns)
        self._polls = polls
        self._source_id = source_id
        self._raises = raises

    @property
    def source_id(self) -> str:
        return self._source_id

    def supports_polling(self) -> bool:
        return self._polls

    def fetch(self, since: datetime | None = None) -> list[RawCampaign]:
        if self._raises is not None:
            raise self._raises
        return list(self._campaigns)


def _campaign(external_id: str, *, trust: str = "verified") -> RawCampaign:
    return RawCampaign(
        source="email",
        external_id=external_id,
        url=None,
        title=f"Brief {external_id}",
        raw_brief=f"Clip our podcast. Reference {external_id}.",
        discovered_at=NOW,
        metadata={"trust": trust, "trust_reason": "because", "from": "a@b.example"},
    )


@pytest.fixture(autouse=True)
def _unwire() -> Any:
    yield
    discovery_tasks.reset_discovery()


@pytest.fixture
def ingested(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Capture what would be persisted, without a database."""
    calls: list[dict[str, Any]] = []

    def _fake_ingest(**kwargs: Any) -> dict[str, Any]:
        calls.append(kwargs)
        if "boom" in kwargs["external_id"]:
            raise ProviderError("this brief is unusable")
        created = not kwargs["external_id"].startswith("dup")
        return {"campaign_id": f"id-{kwargs['external_id']}", "created": created}

    monkeypatch.setattr(discovery_tasks, "ingest_campaign", _fake_ingest)
    return calls


def test_each_campaign_is_ingested_once(ingested: list[dict[str, Any]]) -> None:
    discovery_tasks.configure_discovery(StubSource(_campaign("a"), _campaign("b")))

    result = discovery_tasks.poll_source()

    assert result["ingested"] == ["id-a", "id-b"]
    assert len(ingested) == 2


def test_the_trust_verdict_is_carried_onto_the_row(ingested: list[dict[str, Any]]) -> None:
    """Not left in the source's own head, and not only in the audit event: a
    human deciding whether to believe a brief needs it beside the brief."""
    discovery_tasks.configure_discovery(StubSource(_campaign("a", trust="quarantined")))

    discovery_tasks.poll_source()

    assert ingested[0]["extra"]["trust"] == "quarantined"
    assert ingested[0]["extra"]["trust_reason"] == "because"


def test_a_quarantined_campaign_is_still_ingested(ingested: list[dict[str, Any]]) -> None:
    """Withholding it would let a stranger hide a campaign from the operator by
    sending it badly. It walks the same pipeline, carrying the doubt."""
    discovery_tasks.configure_discovery(StubSource(_campaign("a", trust="quarantined")))

    result = discovery_tasks.poll_source()

    assert result["ingested"] == ["id-a"]


def test_a_campaign_already_known_is_counted_not_repeated(
    ingested: list[dict[str, Any]],
) -> None:
    discovery_tasks.configure_discovery(StubSource(_campaign("dup-1"), _campaign("b")))

    result = discovery_tasks.poll_source()

    assert result["duplicates"] == 1
    assert result["ingested"] == ["id-b"]


def test_one_unusable_brief_does_not_block_the_mailbox_behind_it(
    ingested: list[dict[str, Any]],
) -> None:
    """The failure mode this exists to prevent: a single malformed message at
    the front of the queue stopping every campaign after it, quietly."""
    discovery_tasks.configure_discovery(
        StubSource(_campaign("boom-1"), _campaign("b"), _campaign("c"))
    )

    result = discovery_tasks.poll_source()

    assert result["failures"] == 1
    assert result["ingested"] == ["id-b", "id-c"]


def test_a_source_that_cannot_poll_is_refused() -> None:
    """``supports_polling()`` is False for every platform without an authorised
    listing API, and this is where that answer is honoured rather than worked
    around."""
    discovery_tasks.configure_discovery(StubSource(_campaign("a"), polls=False))

    with pytest.raises(CrosError, match="can be polled"):
        discovery_tasks.poll_source()


def test_polling_with_no_source_configured_refuses() -> None:
    with pytest.raises(CrosError, match="No campaign source"):
        discovery_tasks.poll_source()


class TestSeveralSources:
    """The registry holds more than one, since 2026-09-07.

    It held exactly one before, and Drive won: an operator who had configured a
    folder *and* a mailbox was having the mailbox ignored. That was announced
    once at INFO at start-up and nowhere anybody looks when asking why a brief
    never arrived - and the mailbox is the ingress a campaign platform can
    reach without anybody's written consent, so it was the half that mattered.
    """

    def test_every_configured_source_is_polled(self, ingested: list[dict[str, Any]]) -> None:
        discovery_tasks.configure_discovery(
            StubSource(_campaign("a"), source_id="drive"),
            StubSource(_campaign("b"), source_id="mailbox"),
        )

        result = discovery_tasks.poll_source()

        assert sorted(result["sources"]) == ["drive", "mailbox"]
        assert sorted(result["ingested"]) == ["id-a", "id-b"]

    def test_sources_accumulate_across_calls(self) -> None:
        """A composition root wires them one at a time; the second call must not
        replace the first."""
        discovery_tasks.configure_discovery(StubSource(source_id="drive"))
        discovery_tasks.configure_discovery(StubSource(source_id="mailbox"))

        assert {s.source_id for s in discovery_tasks.configured_sources()} == {
            "drive",
            "mailbox",
        }

    def test_configuring_the_same_source_twice_keeps_one(self) -> None:
        discovery_tasks.configure_discovery(StubSource(source_id="drive"))
        discovery_tasks.configure_discovery(StubSource(source_id="drive"))

        assert len(discovery_tasks.configured_sources()) == 1

    def test_a_source_that_fails_does_not_stop_the_others(
        self, ingested: list[dict[str, Any]]
    ) -> None:
        """A mailbox whose password expired must not cost the Drive folder its
        poll. The same rule one malformed brief already obeys, one level up."""
        discovery_tasks.configure_discovery(
            StubSource(source_id="mailbox", raises=ProviderError("IMAP login failed")),
            StubSource(_campaign("a"), source_id="drive"),
        )

        result = discovery_tasks.poll_source()

        assert result["sources"] == ["drive"]
        assert result["ingested"] == ["id-a"]
        assert result["failures"] == 1

    def test_a_source_that_cannot_poll_is_skipped_rather_than_fatal(
        self, ingested: list[dict[str, Any]]
    ) -> None:
        """A listing source with no consent reports ``supports_polling()``
        False, and it must not take the mailbox down with it."""
        discovery_tasks.configure_discovery(
            StubSource(_campaign("x"), source_id="listing", polls=False),
            StubSource(_campaign("a"), source_id="mailbox"),
        )

        result = discovery_tasks.poll_source()

        assert result["sources"] == ["mailbox"]
        assert result["ingested"] == ["id-a"]

    def test_none_entries_are_skipped(self) -> None:
        """So a composition root can pass a helper's result without testing it."""
        discovery_tasks.configure_discovery(None, StubSource(source_id="drive"), None)

        assert len(discovery_tasks.configured_sources()) == 1


class TestTheListingSweepReportsItself:
    """``poll_listings`` is the ingress with nobody's mailbox in it.

    Its failure is an absence of campaigns and nothing else, which is the exact
    shape `discovery_health` exists to make visible - and until 2026-09-08 it
    was the one poll that wrote no health row at all, so a sweep that had been
    refused for a week looked the same on the phone as a week with no new
    campaigns.
    """

    @pytest.fixture(autouse=True)
    def _health(self, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
        """Capture health writes instead of dropping them, unlike the fixture
        above - here they are the thing under test."""
        calls: list[tuple[str, Any]] = []
        monkeypatch.setattr(
            discovery_tasks,
            "_record_health",
            lambda source_id, *, ok, error=None: calls.append(("record", source_id, ok, error)),
        )
        monkeypatch.setattr(
            discovery_tasks,
            "_forget_health",
            lambda source_id: calls.append(("forget", source_id, None, None)),
        )
        return calls

    @staticmethod
    def _consent(monkeypatch: pytest.MonkeyPatch, *, plans: int) -> None:
        """Stand in for the two rows poll_listings reads before it sweeps."""
        from cros.infrastructure.postgres import consent as consent_module
        from cros.infrastructure.postgres import session as session_module

        @contextmanager
        def _scope() -> Any:
            yield None

        monkeypatch.setattr(session_module, "session_scope", _scope)
        monkeypatch.setattr(
            consent_module,
            "consent_store",
            SimpleNamespace(grants=lambda _s: (), plans=lambda _s: tuple(range(plans))),
        )

    def test_a_sweep_that_worked_says_so(
        self, monkeypatch: pytest.MonkeyPatch, ingested: list[dict[str, Any]], _health: list[Any]
    ) -> None:
        self._consent(monkeypatch, plans=1)
        monkeypatch.setattr(
            discovery_tasks,
            "_listing_source",
            lambda grants, plans: StubSource(_campaign("a"), source_id="listing"),
        )

        result = discovery_tasks.poll_listings()

        assert result["ingested"] == ["id-a"]
        assert _health == [("record", "listing", True, None)]

    def test_a_refused_sweep_is_recorded_before_it_is_raised(
        self, monkeypatch: pytest.MonkeyPatch, _health: list[Any]
    ) -> None:
        """Raising alone puts one exception on the phone at the moment it
        happens; the row is what still says so an hour later."""
        self._consent(monkeypatch, plans=1)
        monkeypatch.setattr(
            discovery_tasks,
            "_listing_source",
            lambda grants, plans: StubSource(
                source_id="listing", raises=CrosError("the platform answered 403")
            ),
        )

        with pytest.raises(CrosError):
            discovery_tasks.poll_listings()

        assert _health[0][:3] == ("record", "listing", False)
        assert "403" in str(_health[0][3])

    def test_nothing_permitted_retires_the_standing_fault(
        self, monkeypatch: pytest.MonkeyPatch, _health: list[Any]
    ) -> None:
        """Consent withdrawn is not a fault. A status board that kept reporting
        the last thing it saw would alarm about a platform nobody is watching."""
        self._consent(monkeypatch, plans=0)
        monkeypatch.setattr(
            discovery_tasks,
            "_listing_source",
            lambda grants, plans: StubSource(source_id="listing", polls=False),
        )

        result = discovery_tasks.poll_listings()

        assert result["ingested"] == []
        assert _health == [("forget", "listing", None, None)]


class TestWhatATimerActuallyWatches:
    """Which ingresses may be counted as broken without anybody being asked.

    A health row is written only by a poll, so switching a poll off freezes
    whatever its last run said. On 2026-09-08 discovery polling was turned off
    with the Drive row sitting at "Google refused the refresh token", and four
    days later the digest was still reporting a way in that had stopped
    working - about a timer that was not running, with a day count climbing on
    its own.
    """

    @staticmethod
    def _settings(**overrides: Any) -> Any:
        """A stand-in for ``Settings`` carrying every switch the function reads.

        Every one of them, deliberately: a namespace missing a switch raises
        ``AttributeError`` rather than returning a wrong answer, and that is the
        behaviour worth keeping. A stub that defaulted the unknown ones to False
        would let a new ingress be added to ``watched_sources`` and silently go
        untested here - which is the class of gap this whole test class exists
        to close.
        """
        defaults = {
            "discovery_poll_enabled": True,
            "listing_discovery_enabled": True,
            "site_scrape_enabled": True,
        }
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def test_a_configured_source_on_a_timer_is_watched(self) -> None:
        discovery_tasks.configure_discovery(StubSource(source_id="drive"))

        assert "drive" in discovery_tasks.watched_sources(self._settings())

    def test_the_switch_being_off_means_nothing_is_watched(self) -> None:
        """The state CROS has been in since the timers were stopped: the source
        is wired - a CLI can still poll it by hand - and nothing fires."""
        discovery_tasks.configure_discovery(StubSource(source_id="drive"))

        watched = discovery_tasks.watched_sources(self._settings(discovery_poll_enabled=False))

        assert "drive" not in watched

    def test_a_source_that_cannot_poll_is_not_watched(self) -> None:
        """Wired and unpollable is the manual ingress. Nothing will ever write
        a health row for it, so nothing may report one."""
        discovery_tasks.configure_discovery(StubSource(source_id="manual", polls=False))

        assert "manual" not in discovery_tasks.watched_sources(self._settings())

    def test_a_source_that_failed_to_wire_is_not_watched(self) -> None:
        """A switch that is on and a Drive grant that would not build is still
        nothing being polled, and the last failure must not read as live."""
        assert discovery_tasks.watched_sources(self._settings()) == frozenset({"listing", "site"})

    def test_the_listing_sweep_has_its_own_switch(self) -> None:
        watched = discovery_tasks.watched_sources(self._settings(listing_discovery_enabled=False))

        assert "listing" not in watched

    def test_the_site_sweep_has_its_own_switch(self) -> None:
        """A third switch, for the same reason the second one exists.

        The aggregator reads a registry that grows in a source file, so an
        operator who has not turned it on must not have a site they added
        yesterday reported as a broken way in today.
        """
        watched = discovery_tasks.watched_sources(self._settings(site_scrape_enabled=False))

        assert "site" not in watched
        assert "listing" in watched
