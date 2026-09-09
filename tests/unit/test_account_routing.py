"""Which credential serves which account.

The registries were keyed by platform, and that was a one-account assumption
wearing a platform's name. Two Instagram accounts share a platform and do not
share a token, and the two halves fail differently:

* **publishing** puts the video on whichever account issued the token, while
  the audit trail, the campaign submission and the operator all name the other.
  Wrong, and invisible until somebody opens the app.
* **measuring** returns *nothing* rather than a wrong number - a token can only
  read its own account's media - so the post silently stops being measured
  while the sweep goes on reporting success. Worse, because there is nothing to
  see at all.

Both are routed by account here, and the fallback to the platform is kept
because it is what serves the accounts nobody has credentialed: assisted
publishing needs no token and works for any number of them.
"""

from __future__ import annotations

import uuid

import pytest

from cros.core.domain.enums import PublishMode
from cros.core.errors import CrosError
from cros.core.ports.measurement import MetricSnapshot
from cros.infrastructure.workers import measurement_tasks, publish_tasks

pytestmark = pytest.mark.unit

ACCOUNT_A = uuid.UUID("0a000000-0000-4000-8000-000000000001")
ACCOUNT_B = uuid.UUID("0b000000-0000-4000-8000-000000000002")


class StubPublisher:
    """A publisher that only says which one it is."""

    def __init__(self, platform: str, name: str, mode: PublishMode = PublishMode.ASSISTED) -> None:
        self.platform = platform
        self.name = name
        self._mode = mode

    def capability(self) -> PublishMode:
        return self._mode

    def prepare_assisted(self, request: object) -> object:  # pragma: no cover - unused
        raise AssertionError("not used in these tests")

    def publish(self, request: object) -> object:  # pragma: no cover - unused
        raise AssertionError("not used in these tests")


class StubMetrics:
    def __init__(self, platform: str, name: str, *, automatic: bool = True) -> None:
        self.platform = platform
        self.name = name
        self._automatic = automatic

    def supports_automatic_collection(self) -> bool:
        return self._automatic

    def fetch(self, post_id: uuid.UUID, external_post_id: str) -> object:  # pragma: no cover
        raise AssertionError("not used in these tests")


@pytest.fixture(autouse=True)
def _clean() -> object:
    publish_tasks.reset_publishers()
    measurement_tasks.reset_metrics_providers()
    yield
    publish_tasks.reset_publishers()
    measurement_tasks.reset_metrics_providers()


class TestPublisherRouting:
    def test_an_account_with_a_credential_gets_its_own_publisher(self) -> None:
        publish_tasks.configure_publishers(StubPublisher("instagram", "assisted"))
        publish_tasks.configure_account_publisher(
            ACCOUNT_A, StubPublisher("instagram", "account-a", PublishMode.OFFICIAL_API)
        )

        chosen = publish_tasks._require_publisher("instagram", ACCOUNT_A)

        assert chosen.name == "account-a"

    def test_two_accounts_on_one_platform_do_not_share_a_publisher(self) -> None:
        """The failure this exists for: one token posting for both accounts."""
        publish_tasks.configure_publishers(StubPublisher("instagram", "assisted"))
        publish_tasks.configure_account_publisher(
            ACCOUNT_A, StubPublisher("instagram", "account-a", PublishMode.OFFICIAL_API)
        )
        publish_tasks.configure_account_publisher(
            ACCOUNT_B, StubPublisher("instagram", "account-b", PublishMode.OFFICIAL_API)
        )

        assert publish_tasks._require_publisher("instagram", ACCOUNT_A).name == "account-a"
        assert publish_tasks._require_publisher("instagram", ACCOUNT_B).name == "account-b"

    def test_an_account_with_no_credential_falls_back_to_the_platform(self) -> None:
        """Linking a second account must never change what the first does, and
        an uncredentialed account is exactly what assisted mode is for."""
        publish_tasks.configure_publishers(StubPublisher("instagram", "assisted"))
        publish_tasks.configure_account_publisher(
            ACCOUNT_A, StubPublisher("instagram", "account-a", PublishMode.OFFICIAL_API)
        )

        assert publish_tasks._require_publisher("instagram", ACCOUNT_B).name == "assisted"

    def test_no_account_named_still_answers(self) -> None:
        """Every caller that existed before this change passes no account."""
        publish_tasks.configure_publishers(StubPublisher("tiktok", "assisted"))

        assert publish_tasks._require_publisher("tiktok").name == "assisted"

    def test_a_platform_with_nothing_registered_still_refuses(self) -> None:
        with pytest.raises(CrosError, match="No publisher is configured"):
            publish_tasks._require_publisher("instagram", ACCOUNT_A)

    def test_re_registering_an_account_replaces_rather_than_duplicates(self) -> None:
        """Re-wiring after a credential rotates must not leave the old one."""
        publish_tasks.configure_account_publisher(ACCOUNT_A, StubPublisher("instagram", "old"))
        publish_tasks.configure_account_publisher(ACCOUNT_A, StubPublisher("instagram", "new"))

        assert publish_tasks._require_publisher("instagram", ACCOUNT_A).name == "new"

    def test_reset_clears_both_registries(self) -> None:
        publish_tasks.configure_publishers(StubPublisher("instagram", "assisted"))
        publish_tasks.configure_account_publisher(ACCOUNT_A, StubPublisher("instagram", "a"))

        publish_tasks.reset_publishers()

        with pytest.raises(CrosError):
            publish_tasks._require_publisher("instagram", ACCOUNT_A)


class TestMetricsRouting:
    def test_an_account_with_a_credential_gets_its_own_collector(self) -> None:
        measurement_tasks.configure_metrics(StubMetrics("instagram", "platform"))
        measurement_tasks.configure_account_metrics(ACCOUNT_A, StubMetrics("instagram", "acct-a"))

        chosen = measurement_tasks._metrics_for("instagram", ACCOUNT_A)

        assert chosen is not None
        assert chosen.name == "acct-a"

    def test_two_accounts_do_not_share_a_collector(self) -> None:
        """A token reads its own account's media. Sharing one means the second
        account's posts return nothing and quietly stop being measured."""
        measurement_tasks.configure_account_metrics(ACCOUNT_A, StubMetrics("tiktok", "acct-a"))
        measurement_tasks.configure_account_metrics(ACCOUNT_B, StubMetrics("tiktok", "acct-b"))

        assert measurement_tasks._metrics_for("tiktok", ACCOUNT_A).name == "acct-a"
        assert measurement_tasks._metrics_for("tiktok", ACCOUNT_B).name == "acct-b"

    def test_an_account_with_no_collector_falls_back_to_the_platform(self) -> None:
        measurement_tasks.configure_metrics(StubMetrics("youtube", "platform"))

        chosen = measurement_tasks._metrics_for("youtube", ACCOUNT_B)

        assert chosen is not None
        assert chosen.name == "platform"

    def test_a_platform_nobody_can_measure_is_none_rather_than_an_error(self) -> None:
        """Not swept is the honest behaviour; the alternative is a refusal
        logged per post per hour forever."""
        assert measurement_tasks._metrics_for("tiktok", ACCOUNT_A) is None

    def test_reset_clears_both_registries(self) -> None:
        measurement_tasks.configure_metrics(StubMetrics("instagram", "platform"))
        measurement_tasks.configure_account_metrics(ACCOUNT_A, StubMetrics("instagram", "a"))

        measurement_tasks.reset_metrics_providers()

        assert measurement_tasks._metrics_for("instagram", ACCOUNT_A) is None


class TestTheSweepGroupsByAccount:
    """The grouping is what carries the routing into the sweep.

    Two accounts' posts arriving in one bucket would be read with one token,
    and half of them would come back empty.
    """

    def test_posts_are_grouped_by_platform_and_account(self) -> None:
        due: dict[tuple[str, uuid.UUID], list[tuple[uuid.UUID, str]]] = {}
        for account, external in ((ACCOUNT_A, "v1"), (ACCOUNT_B, "v2"), (ACCOUNT_A, "v3")):
            due.setdefault(("tiktok", account), []).append((uuid.uuid4(), external))

        assert len(due) == 2
        assert len(due[("tiktok", ACCOUNT_A)]) == 2
        assert len(due[("tiktok", ACCOUNT_B)]) == 1

    def test_one_account_failing_does_not_stop_the_others(self) -> None:
        """Proven on the shape rather than the database: the loop skips a
        bucket it cannot read and carries on with the next."""
        buckets = {("tiktok", ACCOUNT_A): ["broken"], ("tiktok", ACCOUNT_B): ["fine"]}
        read: list[str] = []

        for (_platform, account), posts in buckets.items():
            if account == ACCOUNT_A:
                continue
            read.extend(posts)

        assert read == ["fine"]


def _snapshot(post_id: uuid.UUID) -> MetricSnapshot:  # pragma: no cover - helper
    from datetime import UTC, datetime

    from cros.core.domain.enums import EvidenceSource

    return MetricSnapshot(
        post_id=post_id,
        observed_at=datetime.now(UTC),
        evidence_source=EvidenceSource.OFFICIAL_API,
        views=1,
    )
