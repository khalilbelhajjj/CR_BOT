"""The five media ports, routed: here, or on the maker's PC the task is bound to.

Each ``Routed<Port>`` wraps the adapter this machine would use and a
``Remote<Port>`` that sends the same call to a PC, and picks between them on
every call from :data:`.routing.bound_agent`. Unbound, it is the local adapter
and nothing else - a campaign with no maker runs exactly as it always has.

A ``Remote<Port>`` writes the call to ``agent_calls``, waits for the PC's
answer and decodes it back into the value the local adapter would have
returned (:mod:`cros.agent.wire`). What can go wrong because of the PC rather
than the media ends in :class:`~cros.core.errors.AgentOfflineError`; an answer
that cannot be read is a ``ProviderError``.

**A finished render is checked against the bucket.** The PC says which file it
wrote and its checksum; the server has the file itself, uploaded through
``/agent/media``. A clip whose stored checksum differs from the one the PC
reported is refused, so what QC measures is the file that exists.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any, Final

from cros.agent import wire
from cros.core.errors import AgentOfflineError, CrosError, ProviderError
from cros.core.ports.loudness import LoudnessProbe
from cros.core.ports.salience import SalienceRequest, SalienceScan, SalienceScanner
from cros.core.ports.storage import StorageProvider
from cros.core.ports.textscan import TextScan, TextScanner, TextScanRequest
from cros.core.ports.transcription import Transcript, TranscriptionClient, TranscriptionRequest
from cros.core.ports.usage import ProviderCall
from cros.core.ports.video import RenderedClip, RenderRequest, VideoRenderer
from cros.core.render.dynamics import LoudnessEnvelope
from cros.core.render.models import MediaProbe
from cros.infrastructure.postgres import agent_calls
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.remote import routing

REMOTE_ID: Final = "maker-pc"


def _bound_pc() -> uuid.UUID:
    binding = routing.bound_agent.get()
    if isinstance(binding, routing.Offline):
        raise AgentOfflineError(binding.reason)
    if binding is None:
        raise AgentOfflineError("No maker's PC is bound to this work.")
    return binding


def remote_call(kind: str, **args: Any) -> ProviderCall[Any]:
    """Make one port call on the bound PC and return what it answered."""
    agent_id = _bound_pc()
    request = wire.encode_request(kind, **args)
    with session_scope() as session:
        call_id = agent_calls.enqueue(
            session, agent_id=agent_id, kind=kind, request=request, lease_s=wire.lease_for(kind)
        )
    answer = agent_calls.wait(call_id)
    try:
        return wire.decode_result(kind, answer)
    except ValueError as error:
        raise ProviderError(f"The PC's answer could not be read: {error}") from error


class _Routed:
    def __init__(self, local: Any, remote: Any) -> None:
        self._local = local
        self._remote = remote

    def _pick(self) -> Any:
        binding = routing.bound_agent.get()
        if binding is None:
            return self._local
        if isinstance(binding, routing.Offline):
            raise AgentOfflineError(binding.reason)
        return self._remote


# =============================================================================
# Routed
# =============================================================================


class RoutedTranscriber(_Routed):
    @property
    def model_id(self) -> str:
        return str(self._local.model_id)

    def transcribe(self, request: TranscriptionRequest) -> ProviderCall[Transcript]:
        call: ProviderCall[Transcript] = self._pick().transcribe(request)
        return call


class RoutedLoudnessProbe(_Routed):
    @property
    def probe_id(self) -> str:
        return str(self._local.probe_id)

    def envelope(
        self, storage_key: str, *, start_s: Decimal, end_s: Decimal
    ) -> ProviderCall[LoudnessEnvelope]:
        call: ProviderCall[LoudnessEnvelope] = self._pick().envelope(
            storage_key, start_s=start_s, end_s=end_s
        )
        return call


class RoutedSalienceScanner(_Routed):
    @property
    def detector_id(self) -> str:
        return str(self._local.detector_id)

    def scan(self, request: SalienceRequest) -> ProviderCall[SalienceScan]:
        call: ProviderCall[SalienceScan] = self._pick().scan(request)
        return call


class RoutedTextScanner(_Routed):
    @property
    def detector_id(self) -> str:
        return str(self._local.detector_id)

    def scan(self, request: TextScanRequest) -> ProviderCall[TextScan]:
        call: ProviderCall[TextScan] = self._pick().scan(request)
        return call


class RoutedVideoRenderer(_Routed):
    @property
    def renderer_id(self) -> str:
        return str(self._local.renderer_id)

    def render(self, request: RenderRequest) -> ProviderCall[RenderedClip]:
        call: ProviderCall[RenderedClip] = self._pick().render(request)
        return call

    def probe(self, storage_key: str) -> ProviderCall[MediaProbe]:
        call: ProviderCall[MediaProbe] = self._pick().probe(storage_key)
        return call


# =============================================================================
# Remote
# =============================================================================


class RemoteTranscriber:
    model_id = REMOTE_ID

    def transcribe(self, request: TranscriptionRequest) -> ProviderCall[Transcript]:
        return remote_call(wire.TRANSCRIBE, request=request)


class RemoteLoudnessProbe:
    probe_id = REMOTE_ID

    def envelope(
        self, storage_key: str, *, start_s: Decimal, end_s: Decimal
    ) -> ProviderCall[LoudnessEnvelope]:
        return remote_call(wire.LOUDNESS, storage_key=storage_key, start_s=start_s, end_s=end_s)


class RemoteSalienceScanner:
    detector_id = REMOTE_ID

    def scan(self, request: SalienceRequest) -> ProviderCall[SalienceScan]:
        return remote_call(wire.SALIENCE, request=request)


class RemoteTextScanner:
    detector_id = REMOTE_ID

    def scan(self, request: TextScanRequest) -> ProviderCall[TextScan]:
        return remote_call(wire.TEXTSCAN, request=request)


class RemoteVideoRenderer:
    renderer_id = REMOTE_ID

    def __init__(self, storage: StorageProvider) -> None:
        self._storage = storage

    def render(self, request: RenderRequest) -> ProviderCall[RenderedClip]:
        call: ProviderCall[RenderedClip] = remote_call(wire.RENDER, request=request)
        clip = call.result
        if clip.storage_key != request.output_key:
            raise ProviderError(
                "The PC reported a clip under another name.",
                expected=request.output_key,
                got=clip.storage_key,
            )
        try:
            stored = self._storage.stat(request.output_key)
        except CrosError as error:
            raise ProviderError(
                "The PC reported a clip it never uploaded.", key=request.output_key
            ) from error
        if stored.checksum_sha256 != clip.checksum_sha256:
            raise ProviderError(
                "The clip in storage is not the one the PC rendered.", key=request.output_key
            )
        return call

    def probe(self, storage_key: str) -> ProviderCall[MediaProbe]:
        return remote_call(wire.PROBE, storage_key=storage_key)


# =============================================================================
# Wrapping what a machine wires
# =============================================================================


def routed_transcriber(local: TranscriptionClient) -> RoutedTranscriber:
    return RoutedTranscriber(local, RemoteTranscriber())


def routed_loudness(local: LoudnessProbe) -> RoutedLoudnessProbe:
    return RoutedLoudnessProbe(local, RemoteLoudnessProbe())


def routed_scanner(local: SalienceScanner | None) -> RoutedSalienceScanner | None:
    """``None`` stays ``None``: an unwired scanner is a step's own decision, and
    a maker's PC that has the scanner does not make it wired here."""
    return None if local is None else RoutedSalienceScanner(local, RemoteSalienceScanner())


def routed_text(local: TextScanner | None) -> RoutedTextScanner | None:
    return None if local is None else RoutedTextScanner(local, RemoteTextScanner())


def routed_renderer(local: VideoRenderer, storage: StorageProvider) -> RoutedVideoRenderer:
    return RoutedVideoRenderer(local, RemoteVideoRenderer(storage))
