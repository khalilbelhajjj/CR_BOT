"""Where publishing actually gets attached (SPEC 6.1, M6).

The adapter existing is not the same as the process using it - the lesson
``wiring`` was written for. Publishing has a second half the LLM does not: the
risk gate refuses to assess a campaign whose publishing capability nobody
declared, so a process that registered publishers and stayed silent about them
would hand packages to humans while parking every campaign at ``LEGAL_REVIEW``.
These tests hold the two halves together.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from cros.core.config import Settings
from cros.core.domain.enums import PublishMode
from cros.core.errors import CrosError
from cros.infrastructure.providers.wiring import (
    configure_providers_from_settings,
    configure_publishing_from_settings,
)
from cros.infrastructure.publishing import ASSISTED_PLATFORMS
from cros.infrastructure.workers import pipeline, publish_tasks

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    publish_tasks.reset_publishers()
    pipeline.reset_publishing()
    yield
    publish_tasks.reset_publishers()
    pipeline.reset_publishing()


def _settings(**overrides: object) -> Settings:
    return Settings(**overrides)  # type: ignore[arg-type]


class TestPublishingWiring:
    def test_every_declared_platform_gets_a_publisher(self) -> None:
        configure_publishing_from_settings(_settings())

        for platform in ASSISTED_PLATFORMS:
            publisher = publish_tasks._require_publisher(platform)
            assert publisher.platform == platform
            assert publisher.capability() is PublishMode.ASSISTED

    def test_a_platform_nobody_declared_still_refuses(self) -> None:
        """The wiring is a list, not a default. A publisher invented for an
        unknown platform would be a decision about how something gets posted."""
        configure_publishing_from_settings(_settings())

        with pytest.raises(CrosError, match="No publisher is configured"):
            publish_tasks._require_publisher("bluesky")

    def test_it_declares_the_capability_to_the_risk_gate(self) -> None:
        """The half that is easy to forget.

        Read off the module rather than through the gate because the gate needs
        a campaign and a database, and what is being asserted here is only that
        the wiring spoke - the gate's own reading of ASSISTED is tested in the
        risk suite.
        """
        assert pipeline._publishing is None

        mode = configure_publishing_from_settings(_settings())

        assert mode is PublishMode.ASSISTED
        assert pipeline._publishing is not None
        assert pipeline._publishing.publish_mode is PublishMode.ASSISTED

    def test_a_youtube_grant_upgrades_that_platform_and_leaves_the_others(self) -> None:
        """The rung is per platform, even though the declared mode is one number.

        A TikTok campaign must not be priced as if it could publish itself
        because a YouTube grant happens to exist in the same process.
        """
        configure_publishing_from_settings(
            _settings(
                youtube_client_id="client-id",
                youtube_client_secret="client-secret",
                youtube_refresh_token="1//0grefresh",
            )
        )

        assert publish_tasks._require_publisher("youtube").capability() is PublishMode.OFFICIAL_API
        assert publish_tasks._require_publisher("tiktok").capability() is PublishMode.ASSISTED
        assert publish_tasks._require_publisher("instagram").capability() is PublishMode.ASSISTED

    def test_the_declared_mode_is_the_best_rung_any_platform_reaches(self) -> None:
        """What the risk gate is actually asking: can this system publish
        without a human? Yes, as soon as one platform can."""
        mode = configure_publishing_from_settings(
            _settings(
                youtube_client_id="client-id",
                youtube_client_secret="client-secret",
                youtube_refresh_token="1//0grefresh",
            )
        )

        assert mode is PublishMode.OFFICIAL_API
        assert pipeline._publishing is not None
        assert pipeline._publishing.publish_mode is PublishMode.OFFICIAL_API

    def test_a_partial_youtube_grant_stays_assisted(self) -> None:
        """Half a credential is not a capability.

        Declaring OFFICIAL_API here would have the risk gate price a campaign
        against an upload that fails on the first token exchange.
        """
        mode = configure_publishing_from_settings(
            _settings(youtube_client_id="client-id", youtube_client_secret="client-secret")
        )

        assert mode is PublishMode.ASSISTED
        assert publish_tasks._require_publisher("youtube").capability() is PublishMode.ASSISTED

    def test_no_model_key_does_not_stop_publishing_being_wired(self) -> None:
        """Two different failures, and they should not share a fate.

        A machine with no ``CROS_ANTHROPIC_API_KEY`` cannot parse a brief. It
        can still hand a rendered clip to a human, and saying otherwise would
        make one missing key look like a system with no publishing path.
        """
        wired = configure_providers_from_settings(_settings(anthropic_api_key=""))

        assert wired is False
        assert pipeline._publishing is not None
        assert publish_tasks._require_publisher(ASSISTED_PLATFORMS[0])
