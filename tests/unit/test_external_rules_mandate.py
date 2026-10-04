"""Whether a campaign told us to read one exact document.

The tests that carry weight here are the refusals, and the heaviest is the one
that proves this never becomes a host allowlist. A mandate that matched on host
would make every file on ``docs.google.com`` readable because one campaign linked
one document - which is precisely the thing a `FetchGrant` is for and precisely
what nobody at Google has given.
"""

from __future__ import annotations

from cros.campaign.external_rules.mandate import (
    Mandate,
    MandateVerdict,
    mandate_key,
    mandates_from,
    may_read,
)
from cros.core.scoring.models import ExternalRuleset, RulesetKind, RulesetState

DOC = "https://docs.google.com/document/d/1AbCdEf_GhIjK/edit?usp=sharing"


def _ruleset(
    url: str | None = DOC,
    *,
    source_id: str = "rs_000000000001",
    kind: RulesetKind = RulesetKind.DOC,
    state: RulesetState = RulesetState.REFERENCED,
    mandatory: bool = True,
) -> ExternalRuleset:
    return ExternalRuleset(
        source_id=source_id,
        label="Google Docs",
        kind=kind,
        state=state,
        mandatory=mandatory,
        detected_by="materials_link",
        url=url,
    )


def _mandates(*rulesets: ExternalRuleset, campaign: str = "c-1") -> dict[str, Mandate]:
    return mandates_from((campaign, r) for r in rulesets)


# =============================================================================
# The one failure this module may not have
# =============================================================================


def test_a_sibling_document_on_a_mandated_host_is_refused() -> None:
    """The whole difference between a mandate and an allowlist.

    One campaign naming one Google Doc must not make every file on
    ``docs.google.com`` readable. Nobody at Google granted anything; the authority
    is the advertiser naming *this* document.
    """
    mandates = _mandates(_ruleset())
    other = "https://docs.google.com/document/d/9ZzZzZz_Other/edit"

    decision = may_read(other, mandates=mandates)

    assert decision.verdict is MandateVerdict.NOT_MANDATED
    assert decision.allowed is False


def test_the_host_root_is_refused_even_though_a_document_on_it_is_mandated() -> None:
    mandates = _mandates(_ruleset())
    assert (
        may_read("https://docs.google.com/", mandates=mandates).verdict
        is MandateVerdict.NOT_MANDATED
    )


def test_a_prefix_of_a_mandated_url_is_not_a_match() -> None:
    """No prefix mode, and none to be added later.

    A folder listing is a different document from a file inside it, and the
    detector already emits a row per thing it found.
    """
    mandates = _mandates(_ruleset())
    assert (
        may_read("https://docs.google.com/document/d/1AbCdEf_GhIjK", mandates=mandates).verdict
        is MandateVerdict.NOT_MANDATED
    )


def test_the_query_is_part_of_the_key_so_two_ids_cannot_collapse_into_one() -> None:
    """The quiet widening that dropping the query would have been.

    Plenty of hosts carry the document id in the query rather than the path, and
    a key that ignored it would make ``?id=A`` and ``?id=B`` the same document.
    """
    mandated = "https://example.test/open?id=AAA"
    mandates = _mandates(_ruleset(mandated))

    assert may_read(mandated, mandates=mandates).allowed is True
    assert (
        may_read("https://example.test/open?id=BBB", mandates=mandates).verdict
        is MandateVerdict.NOT_MANDATED
    )


# =============================================================================
# The key
# =============================================================================


def test_the_fragment_is_dropped_because_it_never_reaches_the_server() -> None:
    assert mandate_key(DOC + "#heading=h.abc") == mandate_key(DOC)


def test_scheme_and_host_fold_but_the_path_does_not() -> None:
    """A Google document id is case-sensitive.

    Lower-casing the path would make two different documents one key, which is
    the same widening as dropping the query.
    """
    assert mandate_key("https://DOCS.Google.COM/a/B") == "https://docs.google.com/a/B"
    assert mandate_key("https://docs.google.com/a/B") != mandate_key("https://docs.google.com/a/b")


# =============================================================================
# The refusals that are not about matching
# =============================================================================


def test_a_mandated_url_is_allowed_and_names_the_row_that_authorised_it() -> None:
    """A read whose authority cannot be named afterwards is unauditable."""
    decision = may_read(DOC, mandates=_mandates(_ruleset()))

    assert decision.verdict is MandateVerdict.ALLOWED
    assert decision.mandate is not None
    assert decision.mandate.campaign_id == "c-1"
    assert decision.mandate.source_id == "rs_000000000001"
    assert "rs_000000000001" in decision.reason


def test_plain_http_is_refused_before_any_row_is_consulted() -> None:
    """A mandate cannot make a malformed request safe."""
    insecure = "http://docs.google.com/document/d/1AbCdEf_GhIjK/edit?usp=sharing"
    assert (
        may_read(insecure, mandates=_mandates(_ruleset(insecure))).verdict
        is MandateVerdict.UNFETCHABLE
    )


def test_a_url_carrying_credentials_is_refused_however_it_was_named() -> None:
    url = "https://user:pw@example.test/doc"
    assert may_read(url, mandates=_mandates(_ruleset(url))).verdict is MandateVerdict.UNFETCHABLE


def test_a_chat_invitation_is_a_persons_errand_and_never_a_fetch() -> None:
    """Calling it NOT_MANDATED would imply a retry might help. Nothing can."""
    url = "https://discord.gg/abcdef"
    decision = may_read(url, mandates=_mandates(_ruleset(url, kind=RulesetKind.CHAT)))
    assert decision.verdict is MandateVerdict.NOT_A_DOCUMENT


def test_a_nicety_is_not_an_instruction() -> None:
    decision = may_read(DOC, mandates=_mandates(_ruleset(mandatory=False)))
    assert decision.verdict is MandateVerdict.NOT_MANDATORY


def test_a_document_already_read_is_not_fetched_again() -> None:
    decision = may_read(DOC, mandates=_mandates(_ruleset(state=RulesetState.PARSED)))
    assert decision.verdict is MandateVerdict.ALREADY_READ


def test_an_unreachable_row_is_still_allowed_because_a_retry_is_the_point() -> None:
    """UNREACHABLE is not covering, so it stays in the queue.

    A 403 yesterday is not an instruction to stop; the state exists so the
    failure is on the record and the retry is deliberate.
    """
    decision = may_read(DOC, mandates=_mandates(_ruleset(state=RulesetState.UNREACHABLE)))
    assert decision.verdict is MandateVerdict.ALLOWED


# =============================================================================
# The index
# =============================================================================


def test_a_ruleset_with_no_url_is_absent_rather_than_keyed() -> None:
    """121 rows on the live base are a label and no href.

    A person has to go and find those, and giving them a key would hide that
    there is nothing for a reader to request.
    """
    assert mandates_from([("c-1", _ruleset(None))]) == {}


def test_an_empty_index_refuses_everything() -> None:
    """Default deny, the same property ``may_fetch`` has.

    Turning this subsystem on cannot happen by the index being empty.
    """
    assert may_read(DOC, mandates={}).verdict is MandateVerdict.NOT_MANDATED
