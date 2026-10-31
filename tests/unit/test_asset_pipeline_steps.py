"""The content pipeline's table, checked against the state machine (SPEC 23).

The same class of test as ``test_pipeline_steps.py`` next to it: the campaign
walk's table is asserted against ``CAMPAIGN_MACHINE``, and this asserts the
asset walk's against ``ASSET_MACHINE``. A step wired to a state the machine
forbids should fail a test rather than fail on an operator's asset at 2am.

Nothing here touches a database. Every step is called through a table lookup,
not invoked, so this runs with no infrastructure at all.
"""

from __future__ import annotations

from itertools import pairwise
from pathlib import Path

import pytest

from cros.core.domain.enums import AssetState
from cros.core.domain.state_machine import ASSET_MACHINE
from cros.core.errors import CrosError
from cros.core.services.kill_switch import CRITICAL_OPERATIONS
from cros.infrastructure.workers import asset_tasks
from cros.infrastructure.workers.asset_tasks import media_type_for
from cros.infrastructure.workers.guards import is_guarded
from cros.infrastructure.workers.pipeline import ASSET_STEPS, asset_stops_at

pytestmark = pytest.mark.unit


# =============================================================================
# The table agrees with the machine
# =============================================================================


def test_every_step_is_keyed_on_a_real_asset_state() -> None:
    for state in ASSET_STEPS:
        assert state in ASSET_MACHINE.states


def test_no_step_is_wired_to_a_terminal_state() -> None:
    """A step on a terminal state would refuse every time it ran."""
    for state in ASSET_STEPS:
        assert not ASSET_MACHINE.is_terminal(state)


def test_the_states_with_no_step_are_the_ones_that_should_stop() -> None:
    """Each stopping point is a different reason to stop, and all of them are
    reasons: a state that should advance and has no step is an asset that
    silently stops moving."""
    stopping = {state for state in ASSET_MACHINE.states if asset_stops_at(state)}
    assert stopping == {
        # A crash between ingestion's two transitions. Re-driving it would
        # download again on top of a partial upload, so a human looks.
        AssetState.DOWNLOADING.value,
        AssetState.FAILED.value,
        AssetState.PURGED.value,
    }
    # INDEXED used to be here, with the note "M4's work: the asset is a queue
    # of spans and nothing here cuts". Nothing cutting was the defect: the clip
    # pipeline began at MOMENT_DETECTED, a state only a typed command could
    # produce, so every automatic step after it was unreachable and the bot
    # made no videos on its own.
    assert AssetState.INDEXED.value in ASSET_STEPS


#: What one call to ``advance_asset`` walks, in order.
HAPPY_PATH = (
    AssetState.REGISTERED.value,
    AssetState.DOWNLOADING.value,
    AssetState.STORED.value,
    AssetState.TRANSCRIBED.value,
    AssetState.INDEXED.value,
)


def test_the_happy_path_is_legal_end_to_end() -> None:
    for source, target in pairwise(HAPPY_PATH):
        assert ASSET_MACHINE.can_transition(source, target), f"{source} -> {target}"


def test_every_state_on_the_happy_path_advances_except_its_ends() -> None:
    """``DOWNLOADING`` is the exception, and it is the interesting one.

    It exists because ingestion is two transitions in one step: an asset found
    there is one whose download crashed midway, and re-driving it would fetch
    again on top of a partial upload. So it stops for a human rather than
    carrying a step of its own.
    """
    advancing = {state for state in HAPPY_PATH if state in ASSET_STEPS}
    assert advancing == {
        AssetState.REGISTERED.value,
        AssetState.STORED.value,
        AssetState.TRANSCRIBED.value,
        # Cuts a clip, and is the one step in this table that does *not* move
        # the asset: there is no state for "indexed and cut", so it guards
        # against cutting twice by refusing when a clip already exists.
        AssetState.INDEXED.value,
    }


# =============================================================================
# Every step is guarded
# =============================================================================


def test_every_step_in_the_table_consults_the_kill_switch() -> None:
    """A step that skipped the switch would keep advancing content after an
    operator stopped the system."""
    for state, step in ASSET_STEPS.items():
        assert is_guarded(step), f"the step for {state} is not guarded"


def test_the_content_operations_are_declared_critical() -> None:
    assert {"ingest_asset", "transcribe_asset", "detect_moments"} <= CRITICAL_OPERATIONS


# =============================================================================
# Refusals that need no database
# =============================================================================


def test_an_unwired_transcriber_refuses_rather_than_defaulting() -> None:
    """There is no fallback transcriber: one that produced an empty transcript
    would produce an asset with no moments and no reason why."""
    asset_tasks.reset_content()
    with pytest.raises(CrosError, match="transcription client"):
        asset_tasks._require_transcriber()


def test_an_unwired_fetcher_refuses() -> None:
    asset_tasks.reset_content()
    with pytest.raises(CrosError, match="media fetcher"):
        asset_tasks._require_fetcher()


def test_an_unwired_storage_refuses() -> None:
    asset_tasks.reset_content()
    with pytest.raises(CrosError, match="object storage"):
        asset_tasks._require_storage()


def test_configure_content_wires_each_provider_independently(storage: object) -> None:
    asset_tasks.reset_content()
    asset_tasks.configure_content(storage=storage)  # type: ignore[arg-type]
    assert asset_tasks._require_storage() is storage
    with pytest.raises(CrosError):
        asset_tasks._require_transcriber()
    asset_tasks.reset_content()


# =============================================================================
# Local media types
# =============================================================================


def test_a_known_container_extension_is_recognised() -> None:
    assert media_type_for(Path("talk.MP4")) == "video/mp4"
    assert media_type_for(Path("media/archive/interview.wav")) == "audio/wav"


def test_an_unknown_extension_is_refused_rather_than_guessed() -> None:
    """A mislabelled asset fails in FFmpeg in M4, where the cause is far less
    obvious than here."""
    with pytest.raises(CrosError, match="extension"):
        media_type_for(Path("notes.txt"))


def test_a_failed_asset_moves_only_where_a_person_can_take_it() -> None:
    """``FAILED`` stopped being terminal so an operator could retry an asset
    whose bytes are still stored, or close one whose media is gone. The safety
    that replaced terminality is this: the walk has no step keyed on the state,
    so nothing automatic can take either edge."""
    assert ASSET_MACHINE.allowed_from(AssetState.FAILED.value) == frozenset(
        {AssetState.STORED.value, AssetState.PURGED.value}
    )
    assert AssetState.FAILED.value not in ASSET_STEPS
    assert asset_stops_at(AssetState.FAILED.value)


# =============================================================================
# Footage with no speech at all reaches the sound detector
# =============================================================================


def test_footage_with_no_speech_is_measured_over_its_own_runtime() -> None:
    """A transcript's duration is where its last segment ends, so a trailer
    under music - 55.4s, 0 segments - measured 0s and skipped the sound
    detector written for it. The asset's runtime is what gets measured."""
    from decimal import Decimal

    from cros.core.policies.content_loader import load_content_policy
    from cros.core.ports.transcription import Transcript
    from cros.core.ports.usage import ProviderCall, Usage
    from cros.core.render.dynamics import LoudnessEnvelope
    from cros.infrastructure.postgres.models import Asset

    asked: list[Decimal] = []

    class Probe:
        probe_id = "fake"

        def envelope(
            self, storage_key: str, *, start_s: Decimal, end_s: Decimal
        ) -> ProviderCall[LoudnessEnvelope]:
            asked.append(end_s)
            return ProviderCall(
                result=LoudnessEnvelope(levels=(), start_s=start_s, window_s=Decimal("0.1")),
                usage=Usage.free("fake"),
            )

    asset_tasks.configure_content(loudness=Probe())
    try:
        asset_tasks._detect(
            Asset(storage_key="assets/x/source", duration_s=55.4453125),
            Transcript(segments=(), language="en", model="m", duration_s=0.0),
            policy=load_content_policy(),
            constraints=None,
        )
    finally:
        asset_tasks.reset_content()

    assert asked == [Decimal("55.4453125")]


def test_a_short_file_gets_room_for_more_than_two_cuts() -> None:
    from decimal import Decimal

    from cros.infrastructure.workers.asset_tasks import separation_for

    assert separation_for(Decimal("55.4453125")) == Decimal("7.9")
    assert separation_for(Decimal("246")) == Decimal("12")
