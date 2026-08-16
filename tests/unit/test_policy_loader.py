"""Ethical policy loading (SPEC 5).

The policy is the deterministic layer's entire vocabulary. Every failure mode
here has the same required outcome: refuse to start. A process running on a
policy it could not read is a process with no denylist that believes it has one.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from cros.core.domain.enums import Verdict
from cros.core.errors import ConfigurationError
from cros.core.policies import DEFAULT_POLICY_PATH, load_policy, reset_policy_cache
from cros.core.policies.loader import EthicalPolicy, PolicyCategory

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _clean_cache() -> None:
    reset_policy_cache()


def _write(tmp_path: Path, body: str, name: str = "policy.yaml") -> Path:
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return path


VALID = """\
policy_version: "9.9"
categories:
  - id: example
    label: An example category
    verdict: REJECT
    rationale: Because this is a test.
    patterns:
      - '\\bforbidden\\b'
"""


class TestShippedPolicy:
    def test_the_default_policy_loads(self) -> None:
        policy = load_policy()
        assert policy.categories
        assert policy.policy_version

    def test_every_category_refuses_or_defers(self) -> None:
        """A denylist that approves is not a denylist."""
        for category in load_policy().categories:
            assert category.verdict in (Verdict.REJECT, Verdict.REVIEW_REQUIRED)

    def test_version_tag_fits_the_database_column(self) -> None:
        """``ethical_reviews.policy_version`` is VARCHAR(32)."""
        assert len(load_policy().version_tag) <= 32

    def test_default_path_points_at_the_shipped_file(self) -> None:
        assert DEFAULT_POLICY_PATH.is_file()


class TestDigest:
    def test_digest_pins_the_file_contents(self, tmp_path: Path) -> None:
        """A version bump that was forgotten is still detectable."""
        first = load_policy(_write(tmp_path, VALID))
        reset_policy_cache()
        edited = VALID.replace("Because this is a test.", "Because the policy changed.")
        second = load_policy(_write(tmp_path, edited))

        assert first.policy_version == second.policy_version
        assert first.content_digest != second.content_digest
        assert first.version_tag != second.version_tag

    def test_identical_bytes_give_an_identical_digest(self, tmp_path: Path) -> None:
        """The digest is over content, not over where the file happens to live."""
        one = load_policy(_write(tmp_path, VALID, "a.yaml"))
        two = load_policy(_write(tmp_path, VALID, "b.yaml"))
        assert one.source_path != two.source_path
        assert one.content_digest == two.content_digest


class TestRefusals:
    def test_missing_file_refuses(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigurationError, match="Cannot read"):
            load_policy(tmp_path / "absent.yaml")

    def test_malformed_yaml_refuses(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigurationError, match="not valid UTF-8 YAML"):
            load_policy(_write(tmp_path, "policy_version: [unclosed\n"))

    def test_non_mapping_refuses(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigurationError, match="must be a YAML mapping"):
            load_policy(_write(tmp_path, "- just\n- a\n- list\n"))

    def test_uncompilable_pattern_refuses(self, tmp_path: Path) -> None:
        body = VALID.replace("'\\bforbidden\\b'", "'([unclosed'")
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_policy(_write(tmp_path, body))

    def test_approve_verdict_refuses(self, tmp_path: Path) -> None:
        """A YAML edit must not be able to whitelist a subject past the model."""
        body = VALID.replace("verdict: REJECT", "verdict: APPROVE")
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_policy(_write(tmp_path, body))

    def test_category_without_patterns_refuses(self, tmp_path: Path) -> None:
        body = VALID.split("    patterns:")[0]
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_policy(_write(tmp_path, body))

    def test_duplicate_category_ids_refuse(self, tmp_path: Path) -> None:
        body = VALID + VALID.split("categories:\n")[1]
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_policy(_write(tmp_path, body))

    def test_unknown_top_level_key_refuses(self, tmp_path: Path) -> None:
        with pytest.raises(ConfigurationError, match="policy schema"):
            load_policy(_write(tmp_path, VALID + "surprise: true\n"))

    def test_file_cannot_declare_its_own_digest(self, tmp_path: Path) -> None:
        body = VALID + 'content_digest: "0000"\n'
        with pytest.raises(ConfigurationError, match="fields the loader computes"):
            load_policy(_write(tmp_path, body))


class TestMatching:
    def test_match_returns_the_pattern_that_fired(self) -> None:
        """The audit trail should carry evidence, not just an assertion."""
        category = PolicyCategory(
            id="c",
            label="C",
            verdict=Verdict.REJECT,
            rationale="r",
            patterns=(r"\bnope\b", r"\bnever\b"),
        )
        assert category.match("this is never fine") == r"\bnever\b"
        assert category.match("all clear") is None

    def test_matching_is_case_insensitive(self) -> None:
        category = PolicyCategory(
            id="c", label="C", verdict=Verdict.REJECT, rationale="r", patterns=(r"\bcasino\b",)
        )
        assert category.match("Visit our CASINO tonight")

    def test_lookup_by_id(self) -> None:
        policy = load_policy()
        first = policy.categories[0]
        assert policy.category(first.id) is first
        assert policy.category("no-such-category") is None


class TestImmutability:
    def test_a_loaded_policy_cannot_be_edited(self) -> None:
        """A policy that can be mutated at runtime is not a policy version."""
        policy = load_policy()
        with pytest.raises(ValidationError):
            policy.policy_version = "hacked"  # type: ignore[misc]

    def test_policy_needs_at_least_one_category(self) -> None:
        with pytest.raises(ValidationError):
            EthicalPolicy(policy_version="1.0", categories=(), content_digest="x")
