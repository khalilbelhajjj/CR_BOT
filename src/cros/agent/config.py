"""Where CROS-Agent keeps its two settings, and where it finds its tools.

Two things are the whole configuration: the dashboard link and this PC's key.
They live in ``%APPDATA%\\CROS-Agent\\agent.json``. On the first start neither
exists, so the program asks for both and writes the file; after that it just
starts. ``--server`` replaces the link (a quick tunnel's address changes when
it restarts) and ``--key`` the key, and either is saved for next time.

The tools - FFmpeg, the face model, a font - come in the folder the program was
unzipped into, and :func:`tools` finds them there.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

APP = "CROS-Agent"


@dataclass(frozen=True, slots=True)
class AgentConfig:
    server: str
    key: str


@dataclass(frozen=True, slots=True)
class Tools:
    """The programs and files the media adapters need on this PC."""

    ffmpeg: str
    ffprobe: str
    font_path: str | None
    caption_font: str
    yunet_model: str | None
    whisper_model: str
    whisper_device: str
    whisper_compute_type: str


def _home(variable: str, fallback: str) -> Path:
    root = os.environ.get(variable)
    return Path(root) if root else Path.home() / fallback


def config_path() -> Path:
    return _home("APPDATA", ".config") / APP / "agent.json"


def cache_dir() -> Path:
    return _home("LOCALAPPDATA", ".cache") / APP / "cache"


def clean_server(link: str) -> str:
    """A pasted link, as the base every route hangs off: no path, no slash."""
    link = link.strip().rstrip("/")
    for suffix in ("/board", "/make", "/account/agent", "/login"):
        if link.endswith(suffix):
            link = link[: -len(suffix)]
    if not link.startswith(("https://", "http://")):
        link = "https://" + link
    return link


def load(path: Path | None = None) -> AgentConfig | None:
    target = path or config_path()
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    server, key = str(data.get("server") or ""), str(data.get("key") or "")
    return AgentConfig(server=server, key=key) if server and key else None


def save(config: AgentConfig, path: Path | None = None) -> Path:
    target = path or config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps({"server": config.server, "key": config.key}, indent=2), encoding="utf-8"
    )
    return target


def resolve(
    *,
    server: str | None,
    key: str | None,
    path: Path | None = None,
    ask: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
) -> AgentConfig:
    """The settings to run with: the file, what the command line changed, and
    whatever is still missing asked for once and saved."""
    stored = load(path)
    chosen_server = clean_server(server) if server else (stored.server if stored else "")
    chosen_key = key.strip() if key else (stored.key if stored else "")
    if not chosen_server:
        say("Paste the dashboard link (the address you open CROS with):")
        chosen_server = clean_server(ask("Link: "))
    if not chosen_key:
        say("Paste this PC's key (made on the PCs page, shown once):")
        chosen_key = ask("Key: ").strip()
    config = AgentConfig(server=chosen_server, key=chosen_key)
    if config != stored:
        written = save(config, path)
        say(f"Saved to {written}")
    return config


def package_dir() -> Path:
    """The folder the program runs from: the unzipped one, or the source tree."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[3]


def _first(*candidates: Path) -> str | None:
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def tools(root: Path | None = None) -> Tools:
    """FFmpeg, the model and the font from the package folder, else the PATH."""
    base = root or package_dir()
    exe = ".exe" if os.name == "nt" else ""
    windows_fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    return Tools(
        ffmpeg=os.environ.get("CROS_FFMPEG_PATH") or _first(base / f"ffmpeg{exe}") or "ffmpeg",
        ffprobe=os.environ.get("CROS_FFPROBE_PATH") or _first(base / f"ffprobe{exe}") or "ffprobe",
        font_path=os.environ.get("CROS_FFMPEG_FONT_PATH")
        or _first(
            base / "fonts" / "DejaVuSans-Bold.ttf",
            base / "fonts" / "arialbd.ttf",
            windows_fonts / "arialbd.ttf",
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        ),
        # Every Windows PC has Arial for the captions; DejaVu is what the
        # server's container has, and what a Linux PC most likely has.
        caption_font=os.environ.get("CROS_CAPTION_FONT")
        or ("Arial" if os.name == "nt" else "DejaVu Sans"),
        yunet_model=os.environ.get("CROS_YUNET_MODEL_PATH")
        or _first(base / "models" / "face_detection_yunet_2023mar.onnx"),
        whisper_model=os.environ.get("CROS_WHISPER_MODEL") or "medium",
        # CPU unless told otherwise: "auto" picks any NVIDIA card, and on a PC
        # without the CUDA libraries the transcription then cannot run at all.
        whisper_device=os.environ.get("CROS_WHISPER_DEVICE") or "cpu",
        whisper_compute_type=os.environ.get("CROS_WHISPER_COMPUTE_TYPE") or "int8",
    )
