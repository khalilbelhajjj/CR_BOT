"""Configuration and manual-discovery tests (SPEC 38, V7 correction #1)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from cros.campaign.discovery.manual import ManualIngestSource, UnauthorisedPollingSource
from cros.core.clock import FrozenClock
from cros.core.config import Settings
from cros.core.errors import ConfigurationError, UnsupportedCapabilityError

pytestmark = pytest.mark.unit


class TestSettings:
    def test_secrets_do_not_leak_in_repr(self) -> None:
        """SPEC 39: an accidental repr() in a log must not print the token."""
        settings = Settings(telegram_bot_token="123456:SECRET-TOKEN-VALUE")
        assert "SECRET-TOKEN-VALUE" not in repr(settings)
        assert "SECRET-TOKEN-VALUE" not in str(settings.telegram_bot_token)
        assert settings.telegram_bot_token.get_secret_value() == "123456:SECRET-TOKEN-VALUE"

    def test_allowed_user_ids_parse_from_csv(self) -> None:
        settings = Settings(telegram_allowed_user_ids="111, 222 ,333")
        assert settings.telegram_allowed_user_ids == frozenset({111, 222, 333})

    def test_empty_allowlist_means_nobody(self) -> None:
        """An unconfigured control plane is closed, not open (SPEC 49)."""
        assert Settings(telegram_allowed_user_ids="").telegram_allowed_user_ids == frozenset()

    def test_non_numeric_user_id_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            Settings(telegram_allowed_user_ids="111,not-a-number")

    def test_telegram_refuses_to_start_without_an_allowlist(self) -> None:
        settings = Settings(telegram_bot_token="123:abc", telegram_allowed_user_ids="")
        with pytest.raises(ConfigurationError, match="ALLOWED_USER_IDS"):
            settings.require_telegram()

    def test_telegram_refuses_to_start_without_a_token(self) -> None:
        settings = Settings(telegram_bot_token="", telegram_allowed_user_ids="111")
        with pytest.raises(ConfigurationError, match="BOT_TOKEN"):
            settings.require_telegram()

    def test_telegram_ready_when_both_present(self) -> None:
        settings = Settings(telegram_bot_token="123:abc", telegram_allowed_user_ids="111")
        token, allowed = settings.require_telegram()
        assert token == "123:abc"
        assert allowed == frozenset({111})

    def test_credential_key_is_required_before_touching_credentials(self) -> None:
        with pytest.raises(ConfigurationError, match="ENCRYPTION_KEY"):
            Settings(credential_encryption_key="").require_credential_encryption_key()

    def test_wrong_database_driver_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="psycopg"):
            Settings(database_url="mysql://user:pass@host/db")

    def test_invalid_log_level_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            Settings(log_level="CHATTY")

    def test_log_level_is_normalised(self) -> None:
        assert Settings(log_level="debug").log_level == "DEBUG"


class TestManualIngestSource:
    def test_does_not_claim_to_poll(self) -> None:
        """V7 #1: no authorised listing API exists, so CROS does not pretend."""
        assert not ManualIngestSource().supports_polling()

    def test_submitted_campaign_is_returned_by_fetch(self) -> None:
        source = ManualIngestSource(clock=FrozenClock(datetime(2026, 1, 1, tzinfo=UTC)))
        source.submit(raw_brief="Clip our podcast. $2 per 1k views.", title="Podcast clips")
        fetched = source.fetch()
        assert len(fetched) == 1
        assert fetched[0].title == "Podcast clips"

    def test_fetch_drains_the_queue(self) -> None:
        source = ManualIngestSource()
        source.submit(raw_brief="brief", title="t")
        assert len(source.fetch()) == 1
        assert source.fetch() == []

    def test_external_id_defaults_to_the_content_hash(self) -> None:
        """Re-submitting an identical brief collides instead of creating a twin."""
        source = ManualIngestSource()
        first = source.submit(raw_brief="same brief", title="a")
        source.fetch()
        second = source.submit(raw_brief="same brief", title="b")
        assert first.external_id == second.external_id

    def test_already_seen_detects_a_repaste(self) -> None:
        source = ManualIngestSource()
        source.submit(raw_brief="Clip our   podcast.", title="t")
        assert source.already_seen("Clip our podcast.")
        assert not source.already_seen("A different brief.")

    def test_since_filter(self) -> None:
        clock = FrozenClock(datetime(2026, 1, 1, tzinfo=UTC))
        source = ManualIngestSource(clock=clock)
        source.submit(raw_brief="old", title="old")
        clock.advance(hours=2)
        source.submit(raw_brief="new", title="new")

        recent = source.fetch(since=datetime(2026, 1, 1, 1, 0, tzinfo=UTC))
        assert [c.title for c in recent] == ["new"]
        assert source.pending_count == 1

    def test_empty_brief_is_rejected(self) -> None:
        source = ManualIngestSource()
        with pytest.raises(ValueError):
            source.submit(raw_brief="   ", title="t")


class TestUnauthorisedPollingSource:
    def test_fetch_refuses_rather_than_scraping(self) -> None:
        """SPEC 6.1: there is deliberately no path that degrades into scraping."""
        source = UnauthorisedPollingSource("some-platform")
        assert not source.supports_polling()
        with pytest.raises(UnsupportedCapabilityError, match="manual ingestion"):
            source.fetch()
