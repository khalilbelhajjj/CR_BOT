"""Configuration and manual-discovery tests (SPEC 38, V7 correction #1)."""

from __future__ import annotations

import pathlib
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cros.campaign.discovery.manual import ManualIngestSource, UnauthorisedPollingSource
from cros.core.clock import FrozenClock
from cros.core.config import Settings
from cros.core.errors import ConfigurationError, UnsupportedCapabilityError

pytestmark = pytest.mark.unit


#: The template every deployment is copied from.
_ENV_EXAMPLE = pathlib.Path(__file__).resolve().parents[2] / ".env.example"


class TestSettings:
    def test_secrets_do_not_leak_in_repr(self) -> None:
        """SPEC 39: an accidental repr() in a log must not print the secret."""
        settings = Settings(credential_encryption_key="SECRET-KEY-VALUE")
        assert "SECRET-KEY-VALUE" not in repr(settings)
        assert "SECRET-KEY-VALUE" not in str(settings.credential_encryption_key)
        assert settings.credential_encryption_key.get_secret_value() == "SECRET-KEY-VALUE"

    def test_operator_ids_parse_from_csv(self) -> None:
        settings = Settings(control_operator_ids="111, 222 ,333")
        assert settings.control_operator_ids == frozenset({111, 222, 333})

    def test_an_empty_operator_list_means_nobody(self) -> None:
        """An unconfigured control plane is closed, not open (SPEC 49)."""
        assert Settings(control_operator_ids="").control_operator_ids == frozenset()

    def test_an_empty_operator_list_means_nobody_from_a_dotenv_file(self, tmp_path: Path) -> None:
        """The value ``.env.example`` ships must not kill the process.

        Every other test here passes the field as a kwarg, which pydantic
        takes through the init source and hands straight to the validator.
        The env and dotenv sources do not: a collection is a "complex" type
        and they JSON-decode it first, so an empty list raised SettingsError
        at import instead of parsing to "nobody". Fail-closed turned into
        fail-to-start, and only a real file reproduces it.
        """
        env_file = tmp_path / ".env"
        env_file.write_text("CROS_CONTROL_OPERATOR_IDS=", encoding="utf-8")
        settings = Settings(_env_file=env_file)  # type: ignore[call-arg]
        assert settings.control_operator_ids == frozenset()

    def test_operator_ids_parse_from_csv_in_the_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The environment source decodes too, so CSV must survive it."""
        monkeypatch.setenv("CROS_CONTROL_OPERATOR_IDS", "111, 222")
        settings = Settings(_env_file=tmp_path / "absent.env")  # type: ignore[call-arg]
        assert settings.control_operator_ids == frozenset({111, 222})

    def test_a_non_numeric_operator_id_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            Settings(control_operator_ids="111,not-a-number")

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


class TestTheTemplateIsComplete:
    """``.env.example`` must list every setting, or it cannot be diffed against.

    This is the fix for a trap that has cost this project twice. The standard
    check - diff the key *names* in ``.env`` against ``.env.example`` - assumes
    the template is complete, and twice it was not: the LLM and Whisper blocks
    were missing from a local file, and the whole IMAP block was missing from
    *both*, so the two agreed perfectly while neither had a single email key.
    A diff between two files cannot see what is absent from both.

    So the comparison is against ``Settings`` itself, which is the only thing
    that actually decides what the process reads. The failure mode it prevents
    is the quiet one: pydantic fills a missing key with its default and says
    nothing, so the first symptom is a feature that does not work on a machine
    whose configuration file looks complete.
    """

    def test_every_setting_appears_in_the_template(self) -> None:
        documented = set(
            re.findall(r"^([A-Z_][A-Z0-9_]*)=", _ENV_EXAMPLE.read_text(encoding="utf-8"), re.M)
        )

        missing = sorted(
            f"CROS_{name.upper()}"
            for name in Settings.model_fields
            if f"CROS_{name.upper()}" not in documented
        )

        assert not missing, (
            "these settings exist in core/config.py and nowhere in .env.example, "
            f"so nobody can tell they are unset: {missing}"
        )

    def test_the_template_names_nothing_the_settings_do_not_read(self) -> None:
        """The other direction, which is a different kind of lie.

        A ``CROS_`` line the settings do not read is a value an operator can
        set, restart for, and watch do nothing. Lines without the prefix are
        the compose stack's own (POSTGRES_PASSWORD and friends) and are not
        this class's business.
        """
        known = {f"CROS_{name.upper()}" for name in Settings.model_fields}
        documented = set(
            re.findall(r"^(CROS_[A-Z0-9_]*)=", _ENV_EXAMPLE.read_text(encoding="utf-8"), re.M)
        )

        assert not documented - known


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


def test_the_http_client_never_logs_at_info(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Telegram bot token lives in the request URL.

    ``httpx`` logs every request at INFO as that whole URL, so leaving it at
    INFO writes the credential controlling the entire control plane to stdout
    several times a minute, for ever. ``.env.example`` promises the token is
    never logged; this is the mechanism that keeps the promise, and it is one
    forgotten import away from being untrue again.
    """
    import logging as stdlib_logging

    from cros.core import logging as cros_logging

    monkeypatch.setattr(cros_logging, "_configured", False)
    cros_logging.configure_logging()

    for name in ("httpx", "httpcore"):
        assert stdlib_logging.getLogger(name).level >= stdlib_logging.WARNING, name


def test_an_idle_session_outlives_the_longest_walk_it_could_interrupt() -> None:
    """The lid-closed fix, with the number that makes it safe rather than loud.

    A walk lock is a session advisory lock, and ``walk_lock`` leaves that
    session idle for the whole walk - so a cut-off shorter than the sweep
    task's hard limit would take the lock away from a campaign still being
    walked. Set it below 3900s and the fix for a frozen laptop becomes a
    generator of half-walked campaigns.

    On 2026-10-09 the host slept at 22:08 with a gate walk four minutes into
    its lock. The containers froze, so celery's 3600s soft limit never elapsed
    in container time, the session stayed idle holding the lock, and every
    sweeper tick for the next thirteen hours answered "another worker is
    already advancing this campaign" and moved nothing.
    """
    from cros.infrastructure.workers.sweep_tasks import _SWEEP_HARD_LIMIT_SECONDS

    idle_ms = Settings().database_idle_session_timeout_ms
    assert idle_ms > _SWEEP_HARD_LIMIT_SECONDS * 1000, "a healthy walk would lose its lock mid-step"
