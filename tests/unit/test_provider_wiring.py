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
from cros.infrastructure.workers import asset_tasks, clip_tasks, pipeline, publish_tasks

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _no_database(monkeypatch: pytest.MonkeyPatch) -> None:
    """A unit test has no database, and must learn that at once.

    The wiring reads grants and linked accounts through ``session_scope`` and
    falls back to the environment when that fails - which is the path these
    tests assert. Left alone it dialled the default ``localhost`` URL, waited
    ten seconds for IPv6 to time out and another for the password to be
    refused, on every call: about twenty seconds each, long enough on
    2026-09-15 for the full suite to look hung at 76%.
    """
    from cros.infrastructure.postgres import session as session_module

    def refuse() -> None:
        raise RuntimeError("no database in a unit test")

    monkeypatch.setattr(session_module, "session_scope", refuse)


@pytest.fixture(autouse=True)
def _clean() -> Iterator[None]:
    publish_tasks.reset_publishers()
    pipeline.reset_publishing()
    asset_tasks.reset_content()
    clip_tasks.reset_clips()
    yield
    publish_tasks.reset_publishers()
    pipeline.reset_publishing()
    asset_tasks.reset_content()
    clip_tasks.reset_clips()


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

        A machine that names no local model cannot parse a brief. It can still
        hand a rendered clip to a human, and saying otherwise would make one
        unconfigured model look like a system with no publishing path.

        The missing API key this used to withhold no longer exists: the hosted
        provider was removed on 2026-10-05, so an unnamed local model is now the
        only way the language model can fail to be built at all.
        """
        wired = configure_providers_from_settings(_settings(ollama_model=" "))

        assert wired is False
        assert pipeline._publishing is not None
        assert publish_tasks._require_publisher(ASSISTED_PLATFORMS[0])


def _configure_hooks() -> dict[str, str]:
    """Every ``configure_*`` entry point in the worker package, discovered.

    Discovered rather than listed, because a list here is the thing being
    tested: a hook added to a new machine and forgotten by the wiring is
    exactly the defect, and a test that has to be updated by hand to notice it
    would be updated in the same commit that forgets it.
    """
    import importlib
    import inspect
    import pkgutil

    import cros.infrastructure.workers as workers

    found: dict[str, str] = {}
    for info in pkgutil.iter_modules(workers.__path__):
        module = importlib.import_module(f"{workers.__name__}.{info.name}")
        for name, function in inspect.getmembers(module, inspect.isfunction):
            if name.startswith("configure_") and function.__module__ == module.__name__:
                found[name] = info.name
    return found


class TestEveryMachineIsWired:
    """The eighth defect of one shape, and the guard that should end the family.

    Nine unregistered Celery tasks; a source registry no worker populated;
    ``cli.sweep --once`` with no brief parser; and - found in production on
    2026-08-27 - a worker with no storage, no fetcher, no transcriber and no
    renderer, because ``configure_content`` was called by ``cli.assets`` and by
    nothing else. Seven real assets sat at ``STORED`` with twenty-one spent
    sweep attempts between them.

    Every one was an adapter that existed, was correct, was tested, and was
    never handed to the process that needed it.
    """

    def test_the_wiring_knows_about_every_configure_hook_there_is(self) -> None:
        """A hook the wiring module never names is a machine nobody wired.

        Asserted against the source text on purpose. Half these hooks are only
        *called* when a credential exists - metrics needs a YouTube grant, the
        tagger needs an API key - so "was it called" cannot be the question
        without inventing credentials for the test. "Does the one place that
        wires production know this machine exists" can be, and it is the
        question the four defects above all failed.
        """
        import inspect

        import cros.infrastructure.providers.wiring as wiring

        source = inspect.getsource(wiring)
        missing = sorted(
            f"{module}.{hook}" for hook, module in _configure_hooks().items() if hook not in source
        )

        assert not missing, f"machines the production wiring never mentions: {missing}"

    def test_the_api_process_wires_providers_too(self) -> None:
        """The ninth defect of the same shape, found testing the board by hand.

        ``ControlPlane.present`` asks ``TaskEthicalReleaser.releasable``,
        which calls ``campaign_tasks._require_gate()`` - unconfigured in the
        ``api`` process, since only ``worker``, ``control`` and ``beat`` ever
        called ``configure_providers_from_settings``. ``_clearance_prompts``
        swallows that ``CrosError`` on purpose (a blinked database should cost
        one button, not the whole card), which is exactly what turned a
        missing wire into a clearance button that silently never drew, on
        every campaign, for as long as the board has existed - the CLI was the
        only surface that could ever release a finding.
        """
        import inspect

        import cros.api.app as api_app

        source = inspect.getsource(api_app)
        assert "configure_providers_from_settings" in source

    def test_content_is_wired_on_a_machine_with_no_credentials_at_all(self) -> None:
        """Storage, fetching, transcription and rendering need no key.

        This is the assertion that would have failed for two months. The worker
        wired a model it could not build and stopped; nothing ever asked whether
        it could read a file, transcribe one or render one.
        """
        configure_providers_from_settings(_settings(ollama_model="qwen2.5:14b"))

        assert asset_tasks._storage is not None
        assert asset_tasks._fetcher is not None
        assert asset_tasks._transcriber is not None
        assert clip_tasks._renderer is not None
        # The loudness probe is the one that must always be there. It needs no
        # key and no model - FFmpeg and the bucket, like the renderer beside
        # it - so an unwired one is the silent-absence defect this whole test
        # class exists for: nothing downstream complains, and every clip just
        # quietly holds one framing for its whole length.
        assert clip_tasks._loudness is not None
        # The scanner deliberately is NOT asserted, and that is the change.
        # It needs weights on disk, and with none configured the wiring hands
        # the pipeline nothing rather than falling back to the column-energy
        # measurement that put crops on newspaper headlines - see
        # ``build_salience_scanner``. A centred crop is never worse than a crop
        # in the wrong place, so None here is the correct wiring, not a gap.
        assert clip_tasks._scanner is None

    def test_the_asset_machine_no_longer_refuses_its_first_step(self) -> None:
        """The failure the live database showed, asserted as a refusal that is
        gone: every one of those assets died on this line."""
        configure_providers_from_settings(_settings(ollama_model="qwen2.5:14b"))

        assert asset_tasks._require_storage() is not None
        assert asset_tasks._require_transcriber() is not None

    def test_an_unwired_process_still_refuses_rather_than_guessing(self) -> None:
        """The other half, unchanged: nothing here invents a default. A process
        that never wired anything must still fail loudly at the step."""
        asset_tasks.reset_content()

        with pytest.raises(CrosError, match="No transcription client is configured"):
            asset_tasks._require_transcriber()
