"""The render policy loader (SPEC 24).

Same discipline as the three loaders before it. This one decides what gets
encoded and what counts as a correct clip, so a value that fails open does not
produce an unexplainable decision - it produces an unplayable file, discovered
by a platform after publication.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from cros.core.errors import ConfigurationError
from cros.core.policies import (
    DEFAULT_RENDER_POLICY_PATH,
    load_render_policy,
    reset_render_policy_cache,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    reset_render_policy_cache()


def _document() -> dict[str, Any]:
    return dict(yaml.safe_load(DEFAULT_RENDER_POLICY_PATH.read_text(encoding="utf-8")))


def _write(tmp_path: Path, document: dict[str, Any]) -> Path:
    path = tmp_path / "render_policy.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


def _with(tmp_path: Path, section: str, **changes: Any) -> Path:
    document = _document()
    document[section] = {**document[section], **changes}
    return _write(tmp_path, document)


# =============================================================================
# The shipped file
# =============================================================================


def test_the_shipped_policy_loads() -> None:
    policy = load_render_policy()

    assert policy.policy_version
    assert policy.renderer_version
    assert len(policy.renderer_version) <= 32  # persisted as VARCHAR(32)
    assert policy.encode.video_codec == "h264"


def test_the_version_tag_pins_the_bytes_as_well_as_the_version() -> None:
    """A forgotten version bump is still detectable through the digest."""
    policy = load_render_policy()

    assert policy.version_tag.startswith(f"{policy.policy_version}+")
    assert policy.content_digest[:12] in policy.version_tag


def test_the_shipped_numbers_are_exact_not_floats() -> None:
    """Every decimal in a policy file is quoted, so it parses to what it looks
    like. The loader refuses floats; this checks the shipped file obeys."""
    policy = load_render_policy()

    assert isinstance(policy.encode.loudness_target_lufs, Decimal)
    assert policy.encode.loudness_target_lufs == Decimal("-14.0")
    assert policy.qc.duration_tolerance_s == Decimal("0.250")


def test_the_shipped_caption_band_is_not_empty() -> None:
    captions = load_render_policy().captions

    assert captions.min_font_size_ratio < captions.max_font_size_ratio


# =============================================================================
# Refusals
# =============================================================================


def test_a_missing_file_is_a_configuration_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        load_render_policy(tmp_path / "absent.yaml")


def test_a_file_that_is_not_a_mapping_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "render_policy.yaml"
    path.write_text("- just\n- a list\n", encoding="utf-8")

    with pytest.raises(ConfigurationError, match="mapping"):
        load_render_policy(path)


def test_an_unquoted_decimal_is_refused(tmp_path: Path) -> None:
    """``-14.0`` unquoted is a binary float and is not exactly minus fourteen.
    The loader says so instead of encoding at a level nobody chose."""
    path = _with(tmp_path, "encode", loudness_target_lufs=-14.0)

    with pytest.raises(ConfigurationError, match="quoted"):
        load_render_policy(path)


def test_an_unknown_field_is_refused(tmp_path: Path) -> None:
    """A template file is hand-edited, and a misspelled key that reads as
    "feature off" is the failure mode this forbids."""
    path = _with(tmp_path, "encode", crf_value=20)

    with pytest.raises(ConfigurationError):
        load_render_policy(path)


def test_a_codec_the_renderer_does_not_make_correctly_is_refused(tmp_path: Path) -> None:
    """An unplayable clip is otherwise discovered by the platform, after it has
    been published."""
    path = _with(tmp_path, "encode", video_codec="theora")

    with pytest.raises(ConfigurationError, match="video_codec"):
        load_render_policy(path)


@pytest.mark.parametrize("target", ["-2.0", "-45.0"])
def test_an_unreachable_loudness_target_is_refused(tmp_path: Path, target: str) -> None:
    """Louder than -6 LUFS is clipping and quieter than -30 is inaudible on a
    phone at arm's length. Neither is a target anyone means."""
    path = _with(tmp_path, "encode", loudness_target_lufs=target)

    with pytest.raises(ConfigurationError):
        load_render_policy(path)


def test_inverted_frame_bounds_are_refused(tmp_path: Path) -> None:
    path = _with(tmp_path, "output", min_width=4000)

    with pytest.raises(ConfigurationError, match="inverted"):
        load_render_policy(path)


def test_an_inverted_duration_window_is_refused(tmp_path: Path) -> None:
    path = _with(tmp_path, "output", hard_min_duration_s=600)

    with pytest.raises(ConfigurationError):
        load_render_policy(path)


def test_an_empty_caption_band_is_refused(tmp_path: Path) -> None:
    """min above max would refuse every caption, which is not a policy."""
    path = _with(tmp_path, "captions", min_font_size_ratio="0.500")

    with pytest.raises(ConfigurationError):
        load_render_policy(path)


def test_an_inverted_size_window_is_refused(tmp_path: Path) -> None:
    path = _with(tmp_path, "qc", min_output_bytes=999_999_999)

    with pytest.raises(ConfigurationError):
        load_render_policy(path)


def test_a_negative_duration_tolerance_is_refused(tmp_path: Path) -> None:
    path = _with(tmp_path, "qc", duration_tolerance_s="-0.5")

    with pytest.raises(ConfigurationError):
        load_render_policy(path)


def test_a_file_that_sets_its_own_digest_is_refused(tmp_path: Path) -> None:
    """A policy that lied about its own digest would defeat the point of one."""
    document = _document()
    document["content_digest"] = "0" * 64
    path = _write(tmp_path, document)

    with pytest.raises(ConfigurationError, match="computes"):
        load_render_policy(path)


def test_a_missing_section_is_refused_rather_than_defaulted(tmp_path: Path) -> None:
    """There are no built-in encode settings. A renderer that fell back to one
    would produce clips the recorded policy does not describe."""
    document = _document()
    del document["encode"]
    path = _write(tmp_path, document)

    with pytest.raises(ConfigurationError):
        load_render_policy(path)


# =============================================================================
# Caching
# =============================================================================


def test_the_policy_is_cached_per_path_and_the_cache_can_be_dropped(tmp_path: Path) -> None:
    path = _write(tmp_path, _document())
    first = load_render_policy(path)
    assert load_render_policy(path) is first

    document = _document()
    document["policy_version"] = "1.1"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    assert load_render_policy(path) is first, "still cached until the cache is dropped"

    reset_render_policy_cache()
    assert load_render_policy(path).policy_version == "1.1"
