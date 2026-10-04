"""The fold of what was detected into what is on file.

Two halves, each authoritative about different things: the detector about which
rulesets exist and how to describe them, the table about how far each one has
got. The tests that matter here are the ones about the **direction** the merge may
never move RULE COVERAGE in - no absence of evidence may ever raise it, because
that is approval granted on rules nobody read.
"""

from __future__ import annotations

from cros.campaign.external_rules.merge import merge
from cros.core.domain.rules_spec import RulesSpec
from cros.core.scoring.models import (
    EffectiveRules,
    ExternalRuleset,
    RulesetKind,
    RulesetState,
)


def _ruleset(
    source_id: str = "rs_000000000001",
    *,
    state: RulesetState = RulesetState.REFERENCED,
    label: str = "Google Docs",
    kind: RulesetKind = RulesetKind.DOC,
    detected_by: str = "reference_materials_block",
    spec_delta: RulesSpec | None = None,
) -> ExternalRuleset:
    return ExternalRuleset(
        source_id=source_id,
        label=label,
        kind=kind,
        state=state,
        mandatory=True,
        detected_by=detected_by,
        spec_delta=spec_delta,
    )


def test_a_detected_ruleset_with_nothing_on_file_passes_through_unchanged() -> None:
    detected = (_ruleset(),)
    assert merge(detected, {}) == detected


def test_the_stored_state_wins_so_a_read_document_stays_read() -> None:
    """The whole reason the table exists.

    ``REFERENCED`` is re-derived from the brief on every read; ``PARSED`` is work
    somebody paid for. A merge that let the detector's half win would un-read
    every document on every page load.
    """
    detected = (_ruleset(),)
    stored = {"rs_000000000001": _ruleset(state=RulesetState.PARSED)}

    merged = merge(detected, stored)

    assert len(merged) == 1
    assert merged[0].state is RulesetState.PARSED
    assert merged[0].covers is True


def test_the_detectors_description_wins_so_a_refetched_brief_is_not_stale() -> None:
    """The other half of the split, and it is the opposite direction.

    The label and the rule that found it are cheap to recompute and go stale in
    storage, so a re-fetched brief's own words are the ones the card prints -
    while the state it reached comes off the row.
    """
    detected = (_ruleset(label="reachclipping.com", detected_by="block_unrecognised"),)
    stored = {"rs_000000000001": _ruleset(label="Google Docs", state=RulesetState.PARSED)}

    merged = merge(detected, stored)

    assert merged[0].label == "reachclipping.com"
    assert merged[0].detected_by == "block_unrecognised"
    assert merged[0].state is RulesetState.PARSED


def test_a_row_the_detector_no_longer_finds_is_kept_and_still_blocks() -> None:
    """A re-fetch rewrites the brief; it does not revoke a document's authority.

    Dropping the row would take RULE COVERAGE from 0 to 100 - "we know the corpus
    and it is empty" - on the strength of a scrape. That is the one conclusion
    this subsystem may never reach by accident.
    """
    stored = {"rs_deadbeef0001": _ruleset("rs_deadbeef0001", state=RulesetState.REFERENCED)}

    merged = merge((), stored)

    assert [r.source_id for r in merged] == ["rs_deadbeef0001"]
    assert EffectiveRules(spec=RulesSpec(), rulesets=merged).coverage == 0


def test_an_empty_table_cannot_make_an_unread_corpus_look_read() -> None:
    """The ordinary case on a machine where nothing has been synced.

    Every REFERENCED row still arrives, from the detector, so coverage is 0 for a
    campaign that invokes a document whether or not the table has heard of it.
    """
    merged = merge((_ruleset(),), {})
    assert EffectiveRules(spec=RulesSpec(), rulesets=merged).coverage == 0


def test_a_parsed_document_is_what_takes_coverage_to_100() -> None:
    merged = merge((_ruleset(),), {"rs_000000000001": _ruleset(state=RulesetState.PARSED)})
    assert EffectiveRules(spec=RulesSpec(), rulesets=merged).coverage == 100


def test_the_stored_spec_delta_travels_and_a_detected_one_never_exists() -> None:
    """Constraints come off the row, because only a reader can produce them."""
    spec = RulesSpec()
    merged = merge(
        (_ruleset(),),
        {"rs_000000000001": _ruleset(state=RulesetState.PARSED, spec_delta=spec)},
    )
    assert merged[0].spec_delta is spec


def test_detected_order_is_kept_and_orphans_come_last() -> None:
    """Order is what the card prints in, and the materials link comes first."""
    detected = (
        _ruleset("rs_aaa", label="Google Drive"),
        _ruleset("rs_bbb", label="Google Docs"),
    )
    stored = {
        "rs_bbb": _ruleset("rs_bbb", state=RulesetState.PARSED),
        "rs_zzz": _ruleset("rs_zzz", label="gone from the brief"),
    }

    assert [r.source_id for r in merge(detected, stored)] == ["rs_aaa", "rs_bbb", "rs_zzz"]


def test_a_chat_is_never_covering_however_it_is_stored() -> None:
    """There is no document behind an invitation, so nothing can read it.

    ``UNSUPPORTED`` is outside ``COVERING_STATES``, which is what keeps the five
    Discords in the live base blocking rather than passing.
    """
    merged = merge(
        (_ruleset(kind=RulesetKind.CHAT, state=RulesetState.UNSUPPORTED),),
        {"rs_000000000001": _ruleset(kind=RulesetKind.CHAT, state=RulesetState.UNSUPPORTED)},
    )
    assert merged[0].covers is False
    assert EffectiveRules(spec=RulesSpec(), rulesets=merged).coverage == 0
