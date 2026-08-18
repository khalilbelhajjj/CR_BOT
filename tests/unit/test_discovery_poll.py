"""Polling a source into campaigns (SPEC 16.1).

The step itself is small; what it has to get right is what happens when one
message in a mailbox is bad, and what happens to a message nobody has verified.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from cros.core.errors import CrosError, ProviderError
from cros.core.ports.campaign_source import RawCampaign
from cros.infrastructure.workers import discovery_tasks

pytestmark = pytest.mark.unit

NOW = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)


class StubSource:
    def __init__(self, *campaigns: RawCampaign, polls: bool = True) -> None:
        self._campaigns = list(campaigns)
        self._polls = polls

    @property
    def source_id(self) -> str:
        return "stub"

    def supports_polling(self) -> bool:
        return self._polls

    def fetch(self, since: datetime | None = None) -> list[RawCampaign]:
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

    with pytest.raises(CrosError, match="cannot be polled"):
        discovery_tasks.poll_source()


def test_polling_with_no_source_configured_refuses() -> None:
    with pytest.raises(CrosError, match="No campaign source"):
        discovery_tasks.poll_source()
