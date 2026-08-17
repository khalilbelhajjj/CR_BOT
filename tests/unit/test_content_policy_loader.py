"""The content policy loader (SPEC 22, SPEC 23).

Same discipline as the economic loader's tests, for the same reason: a detector
configuration that fails open produces moments nobody can explain. Every value
is either present and valid in the file, or the loader refuses.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from cros.core.errors import ConfigurationError
from cros.core.policies import (
    DEFAULT_CONTENT_POLICY_PATH,
    SIGNAL_CODES,
    load_content_policy,
    reset_content_policy_cache,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    reset_content_policy_cache()


def _document() -> dict[str, object]:
    return dict(yaml.safe_load(DEFAULT_CONTENT_POLICY_PATH.read_text(encoding="utf-8")))


def _write(tmp_path: Path, document: dict[str, object]) -> Path:
    path = tmp_path / "content_policy.yaml"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")
    return path


# =============================================================================
# The shipped file
# =============================================================================


def test_the_shipped_policy_loads() -> None:
    policy = load_content_policy()

    assert policy.policy_version
    assert policy.detector_version
    assert len(policy.detector_version) <= 32  # moments.detector_version is VARCHAR(32)
    assert set(policy.weights) == set(SIGNAL_CODES)


def test_the_version_tag_pins_the_bytes_as_well_as_the_version() -> None:
    """A forgotten version bump is still detectable through the digest."""
    policy = load_content_policy()
    assert policy.version_tag.startswith(f"{policy.policy_version}+")
    assert policy.content_digest[:12] in policy.version_tag


def test_the_shipped_window_is_inside_its_own_hard_bounds() -> None:
    clip = load_content_policy().clip
    assert clip.hard_min_duration_s <= clip.default_min_duration_s
    assert clip.default_max_duration_s <= clip.hard_max_duration_s


# =============================================================================
# Refusals
# =============================================================================


def test_a_missing_file_is_a_configuration_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError):
        load_content_policy(tmp_path / "absent.yaml")


def test_an_unknown_signal_in_the_weights_is_refused(tmp_path: Path) -> None:
    """A typo would otherwise leave a real signal silently unweighted."""
    document = _document()
    weights = dict(document["weights"])  # type: ignore[call-overload]
    weights["excitement"] = "0.4"
    document["weights"] = weights

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_omitting_a_signal_from_the_weights_is_refused(tmp_path: Path) -> None:
    document = _document()
    weights = dict(document["weights"])  # type: ignore[call-overload]
    weights.pop("asr_confidence")
    document["weights"] = weights

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_a_float_weight_is_refused_rather_than_rounded(tmp_path: Path) -> None:
    """0.35 unquoted is not exactly thirty-five hundredths on any machine."""
    document = _document()
    weights = dict(document["weights"])  # type: ignore[call-overload]
    weights["duration_fit"] = 0.35
    document["weights"] = weights

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_an_inverted_default_window_is_refused(tmp_path: Path) -> None:
    document = _document()
    clip = dict(document["clip"])  # type: ignore[call-overload]
    clip["default_min_duration_s"] = clip["default_max_duration_s"] + 1
    document["clip"] = clip

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_a_target_outside_its_own_window_is_refused(tmp_path: Path) -> None:
    document = _document()
    clip = dict(document["clip"])  # type: ignore[call-overload]
    clip["default_target_duration_s"] = clip["default_max_duration_s"] + 5
    document["clip"] = clip

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_an_empty_density_band_is_refused(tmp_path: Path) -> None:
    """A band whose floor is its ceiling would score every span at zero."""
    document = _document()
    document["density"] = {"min_words_per_second": "4.0", "max_words_per_second": "4.0"}

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_a_score_floor_of_one_is_refused(tmp_path: Path) -> None:
    """Suppressing every moment is not a policy, it is an outage."""
    document = _document()
    selection = dict(document["selection"])  # type: ignore[call-overload]
    selection["min_score"] = "1.0"
    document["selection"] = selection

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_a_policy_that_sets_its_own_digest_is_refused(tmp_path: Path) -> None:
    document = _document()
    document["content_digest"] = "0" * 64

    with pytest.raises(ConfigurationError, match="computes"):
        load_content_policy(_write(tmp_path, document))


def test_a_document_that_is_not_a_mapping_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "content_policy.yaml"
    path.write_text("- a list, not a policy\n", encoding="utf-8")

    with pytest.raises(ConfigurationError, match="mapping"):
        load_content_policy(path)


def test_invalid_yaml_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "content_policy.yaml"
    path.write_text("weights: [unclosed\n", encoding="utf-8")

    with pytest.raises(ConfigurationError, match="YAML"):
        load_content_policy(path)


# =============================================================================
# Queries
# =============================================================================


def test_sentence_endings_survive_a_closing_quote() -> None:
    policy = load_content_policy()
    assert policy.ends_sentence("That is the whole trick.")
    assert policy.ends_sentence('"That is the whole trick."')
    assert not policy.ends_sentence("and then we")
    assert not policy.ends_sentence("")


def test_an_unknown_signal_weight_is_refused_rather_than_returned_as_zero() -> None:
    policy = load_content_policy()
    assert policy.weight("duration_fit") > Decimal("0")
    with pytest.raises(ConfigurationError):
        policy.weight("excitement")


def test_a_negative_weight_is_refused(tmp_path: Path) -> None:
    document = _document()
    weights = dict(document["weights"])  # type: ignore[call-overload]
    weights["speech_density"] = "-0.1"
    document["weights"] = weights

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_weighting_everything_at_zero_is_refused(tmp_path: Path) -> None:
    """It would leave the score undefined and every ranking arbitrary."""
    document = _document()
    document["weights"] = dict.fromkeys(SIGNAL_CODES, "0")

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_a_weight_that_is_not_a_number_is_refused(tmp_path: Path) -> None:
    document = _document()
    weights = dict(document["weights"])  # type: ignore[call-overload]
    weights["duration_fit"] = "quite important"
    document["weights"] = weights

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_a_weight_that_is_not_a_scalar_is_refused(tmp_path: Path) -> None:
    document = _document()
    weights = dict(document["weights"])  # type: ignore[call-overload]
    weights["duration_fit"] = ["0.25"]
    document["weights"] = weights

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_a_pause_threshold_of_zero_is_refused(tmp_path: Path) -> None:
    """It would make every segment boundary a pause, which is no rule at all."""
    document = _document()
    boundaries = dict(document["boundaries"])  # type: ignore[call-overload]
    boundaries["pause_s"] = "0"
    document["boundaries"] = boundaries

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_a_default_window_outside_the_hard_bounds_is_refused(tmp_path: Path) -> None:
    document = _document()
    clip = dict(document["clip"])  # type: ignore[call-overload]
    clip["hard_max_duration_s"] = clip["default_max_duration_s"] - 1
    document["clip"] = clip

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_inverted_hard_bounds_are_refused(tmp_path: Path) -> None:
    document = _document()
    clip = dict(document["clip"])  # type: ignore[call-overload]
    clip["hard_min_duration_s"] = clip["hard_max_duration_s"] + 10
    document["clip"] = clip

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_an_overlap_ratio_of_zero_is_refused(tmp_path: Path) -> None:
    """Zero would forbid moments that merely touch."""
    document = _document()
    selection = dict(document["selection"])  # type: ignore[call-overload]
    selection["max_overlap_ratio"] = "0"
    document["selection"] = selection

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_a_density_floor_of_zero_is_refused(tmp_path: Path) -> None:
    """Words per second cannot be normalised against a floor of nothing."""
    document = _document()
    document["density"] = {"min_words_per_second": "0", "max_words_per_second": "4.0"}

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))


def test_weights_that_are_not_a_mapping_are_refused(tmp_path: Path) -> None:
    document = _document()
    document["weights"] = "duration_fit mostly"

    with pytest.raises(ConfigurationError, match="does not satisfy"):
        load_content_policy(_write(tmp_path, document))
