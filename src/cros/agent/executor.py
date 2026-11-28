"""Run one call the way a worker would have run it here.

The adapters are the worker's own - faster-whisper, the FFmpeg loudness probe,
the face and text scanners, the FFmpeg renderer - built the way
``configure_content_from_settings`` builds them on the operator's machine, but
over :class:`~cros.agent.storage.HttpStorage` and with the tools from this
PC's package folder. Each is built on the first call that needs it, so a PC
that only ever renders never loads a transcription model.

A tool this PC does not have is :class:`ProviderUnavailableError`, which the
loop reports as *unavailable* rather than as a failed call: the server keeps
the media's state instead of failing it over a missing program.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from cros import __version__
from cros.agent import wire
from cros.agent.config import Tools
from cros.core.errors import ProviderUnavailableError
from cros.core.policies import load_render_policy
from cros.core.ports.storage import StorageProvider
from cros.core.ports.usage import ProviderCall


class Executor:
    def __init__(self, storage: StorageProvider, tools: Tools) -> None:
        self._storage = storage
        self._tools = tools
        self._built: dict[str, Any] = {}

    def capabilities(self) -> dict[str, Any]:
        """What this PC says about itself in every hello."""
        return {
            "version": __version__,
            "kinds": list(wire.KINDS),
            "faces": self._tools.yunet_model is not None,
            "whisper_model": self._tools.whisper_model,
            "whisper_device": self._tools.whisper_device,
        }

    def run(self, kind: str, request: dict[str, Any]) -> dict[str, Any]:
        """Decode, run, encode. Raises what the adapter raised."""
        arguments = wire.decode_request(kind, request)
        call: ProviderCall[Any] = self._method(kind)(**arguments)
        return wire.encode_result(kind, call)

    def _method(self, kind: str) -> Callable[..., ProviderCall[Any]]:
        if kind == wire.TRANSCRIBE:
            return self._once("transcriber", self._transcriber).transcribe  # type: ignore[no-any-return]
        if kind == wire.LOUDNESS:
            return self._once("loudness", self._loudness).envelope  # type: ignore[no-any-return]
        if kind == wire.SALIENCE:
            return self._once("faces", self._faces).scan  # type: ignore[no-any-return]
        if kind == wire.TEXTSCAN:
            return self._once("text", self._text).scan  # type: ignore[no-any-return]
        if kind == wire.RENDER:
            return self._once("renderer", self._renderer).render  # type: ignore[no-any-return]
        if kind == wire.PROBE:
            return self._once("renderer", self._renderer).probe  # type: ignore[no-any-return]
        raise ValueError(f"unknown call kind {kind!r}")

    def _once(self, name: str, build: Callable[[], Any]) -> Any:
        if name not in self._built:
            self._built[name] = build()
        return self._built[name]

    def _transcriber(self) -> Any:
        from cros.infrastructure.providers.whisper import WhisperTranscriber

        return WhisperTranscriber(
            storage=self._storage,
            model_size=self._tools.whisper_model,
            device=self._tools.whisper_device,
            compute_type=self._tools.whisper_compute_type,
        )

    def _loudness(self) -> Any:
        from cros.infrastructure.video.loudness import FfmpegLoudnessProbe

        return FfmpegLoudnessProbe(storage=self._storage, ffmpeg_path=self._tools.ffmpeg)

    def _faces(self) -> Any:
        from cros.infrastructure.video.face_scanner import YuNetSalienceScanner

        if not self._tools.yunet_model:
            raise ProviderUnavailableError("This PC has no face model to place the crop with.")
        scanner = YuNetSalienceScanner(
            storage=self._storage,
            ffmpeg_path=self._tools.ffmpeg,
            model_path=self._tools.yunet_model,
        )
        scanner.preflight()
        return scanner

    def _text(self) -> Any:
        from cros.infrastructure.video.text_scanner import MorphologyTextScanner

        scanner = MorphologyTextScanner(storage=self._storage, ffmpeg_path=self._tools.ffmpeg)
        scanner.preflight()
        return scanner

    def _renderer(self) -> Any:
        from cros.infrastructure.video import FfmpegRenderer

        return FfmpegRenderer(
            storage=self._storage,
            policy=load_render_policy(),
            ffmpeg_path=self._tools.ffmpeg,
            ffprobe_path=self._tools.ffprobe,
            font_path=self._tools.font_path,
            caption_font=self._tools.caption_font,
        )
