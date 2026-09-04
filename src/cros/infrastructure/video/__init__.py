"""Video rendering adapters (SPEC 24)."""

from cros.infrastructure.video.ffmpeg_renderer import FfmpegRenderer
from cros.infrastructure.video.salience_scanner import SCANNER_ID, FfmpegSalienceScanner

__all__ = ["SCANNER_ID", "FfmpegRenderer", "FfmpegSalienceScanner"]
