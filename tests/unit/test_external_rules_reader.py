"""The reader that fetches only what a campaign named.

Three properties carry the weight, and two of them are about requests that must
**not** happen:

* a URL nobody mandated costs no request and no wait - the mandate is consulted
  before the pacer and before the network;
* a 200 carrying an application shell or a sign-in page is ``TOO_THIN``, not a
  document. That outcome is the answer to "is this readable without an account",
  and storing the shell as though it were the rules is the quiet failure;
* a successful read stops at ``FETCHED``, which does not cover - so RULE COVERAGE
  cannot move on a fetch.

No network: the fetch is a callable, which is the shape ``PageReader`` already
takes.
"""

from __future__ import annotations

from cros.campaign.external_rules.mandate import Mandate, mandates_from
from cros.campaign.external_rules.reader import (
    MIN_USEFUL_CHARS,
    MandatedReader,
    ReadOutcome,
)
from cros.core.errors import ProviderError
from cros.core.scoring.models import (
    COVERING_STATES,
    ExternalRuleset,
    RulesetKind,
    RulesetState,
)

DOC = "https://docs.google.com/document/d/1AbCdEf/edit"

#: A host with no representation rule, so it is requested exactly as named and
#: the HTML shell threshold still applies to it.
PAGE = "https://mediamaxxing.notion.site/some-page"

#: Comfortably over ``MIN_USEFUL_CHARS`` and shaped like a real rules document.
RULES_HTML = (
    "<html><body><p>" + ("Only creators located in Mexico may enter. " * 20) + "</p></body></html>"
)

#: What a Google Docs ``/edit`` URL answers to a client with no session: an app
#: shell, a couple of hundred characters of furniture, status 200.
SHELL_HTML = "<html><body><div id=app></div><p>Sign in to continue</p></body></html>"


def _mandates(
    *,
    url: str | None = DOC,
    kind: RulesetKind = RulesetKind.DOC,
    state: RulesetState = RulesetState.REFERENCED,
    campaign: str = "c-1",
) -> dict[str, Mandate]:
    ruleset = ExternalRuleset(
        source_id="rs_1",
        label="Google Docs",
        kind=kind,
        state=state,
        mandatory=True,
        detected_by="materials_link",
        url=url,
    )
    return mandates_from([(campaign, ruleset)])


class _Spy:
    """A fetch that records what it was asked for."""

    def __init__(self, answer: str | None = RULES_HTML) -> None:
        self.calls: list[tuple[str, str]] = []
        self._answer = answer

    def __call__(self, url: str, user_agent: str) -> str | None:
        self.calls.append((url, user_agent))
        return self._answer


def _reader(fetch: object, **kwargs: object) -> MandatedReader:
    waits: list[float] = []
    reader = MandatedReader(
        fetch=fetch,  # type: ignore[arg-type]
        sleep=waits.append,
        **kwargs,  # type: ignore[arg-type]
    )
    reader.waits = waits  # type: ignore[attr-defined]
    return reader


# =============================================================================
# The requests that must not happen
# =============================================================================


def test_an_unmandated_url_costs_no_request_at_all() -> None:
    """Not a refused fetch - no fetch. The mandate is checked first."""
    spy = _Spy()
    reader = _reader(spy)

    result = reader.read("https://docs.google.com/document/d/9Other/edit", mandates=_mandates())

    assert result.outcome is ReadOutcome.REFUSED
    assert spy.calls == []


def test_an_unmandated_url_costs_no_wait_either() -> None:
    """A refusal must not spend the pacer's budget.

    Otherwise a caller looping over a list of links would be rate-limited by its
    own refusals, and a pass would slow down in proportion to how wrong it was.
    """
    reader = _reader(_Spy())
    reader.read("https://evil.test/whatever", mandates=_mandates())
    reader.read("https://evil.test/whatever", mandates=_mandates())
    assert reader.waits == []  # type: ignore[attr-defined]


def test_a_chat_invitation_is_never_requested() -> None:
    spy = _Spy()
    reader = _reader(spy)
    url = "https://discord.gg/abc"

    result = reader.read(url, mandates=_mandates(url=url, kind=RulesetKind.CHAT))

    assert result.outcome is ReadOutcome.REFUSED
    assert spy.calls == []


def test_a_document_already_read_is_not_requested_again() -> None:
    spy = _Spy()
    result = _reader(spy).read(DOC, mandates=_mandates(state=RulesetState.PARSED))
    assert result.outcome is ReadOutcome.REFUSED
    assert spy.calls == []


# =============================================================================
# A 200 is not a document
# =============================================================================


def test_an_application_shell_is_too_thin_rather_than_fetched() -> None:
    """The quiet failure this outcome exists to make loud.

    A host with no export rule can answer a session-less client with an app shell
    at status 200. Stored as text it would look exactly like a document whose
    rules happened to be short.

    Asserted against a Notion URL rather than a Google Doc: a Google Doc is
    requested at its export endpoint, which has no shell case at all - see
    ``representation.py``.
    """
    result = _reader(_Spy(SHELL_HTML)).read(PAGE, mandates=_mandates(url=PAGE))

    assert result.outcome is ReadOutcome.TOO_THIN
    assert result.stored is False
    assert "not readable without an account" in result.detail


def test_too_thin_says_how_little_came_back_so_the_threshold_can_be_argued() -> None:
    result = _reader(_Spy(SHELL_HTML)).read(PAGE, mandates=_mandates(url=PAGE))
    assert str(MIN_USEFUL_CHARS) in result.detail


def test_an_absent_page_on_a_plain_host_is_absent_and_not_a_failure() -> None:
    """A document named in a brief and absent from the web is a question for the
    advertiser, not a transport error to retry."""
    result = _reader(_Spy(None)).read(DOC, mandates=_mandates())
    assert result.outcome is ReadOutcome.ABSENT
    assert result.stored is False


def test_a_transport_error_carries_the_providers_own_sentence() -> None:
    def boom(url: str, user_agent: str) -> str | None:
        raise RuntimeError("certificate has expired")

    result = _reader(boom).read(DOC, mandates=_mandates())

    assert result.outcome is ReadOutcome.FAILED
    assert "certificate has expired" in result.detail


# =============================================================================
# A good read, and where it stops
# =============================================================================


def test_a_real_document_is_fetched_and_its_text_kept() -> None:
    result = _reader(_Spy()).read(DOC, mandates=_mandates())

    assert result.outcome is ReadOutcome.FETCHED
    assert result.stored is True
    assert result.text is not None
    assert "Mexico" in result.text


def test_a_fetch_names_the_row_that_authorised_it() -> None:
    """A read whose authority cannot be named afterwards is unauditable."""
    result = _reader(_Spy()).read(DOC, mandates=_mandates())
    assert result.mandate is not None
    assert result.mandate.campaign_id == "c-1"
    assert result.mandate.source_id == "rs_1"


def test_fetching_cannot_move_rule_coverage() -> None:
    """The property, asserted rather than trusted to a docstring.

    ``FETCHED`` is outside ``COVERING_STATES``, so a pass that fetches 194
    documents approves nothing. If somebody adds it to that set, this fails.
    """
    assert RulesetState.FETCHED not in COVERING_STATES


def test_the_user_agent_is_named_on_every_request() -> None:
    """A request that will not say who is making it is one nobody can ask us to
    stop."""
    spy = _Spy()
    _reader(spy).read(DOC, mandates=_mandates())
    assert spy.calls[0][1].startswith("CROS-RulesReader/")


# =============================================================================
# Pacing
# =============================================================================


def test_a_second_read_on_one_host_waits() -> None:
    reader = _reader(_Spy(), requests_per_minute=4)
    reader.read(DOC, mandates=_mandates())
    reader.read(DOC, mandates=_mandates())

    waits = reader.waits  # type: ignore[attr-defined]
    assert len(waits) == 1
    assert 0 < waits[0] <= 15.0


def test_two_hosts_do_not_queue_behind_each_other() -> None:
    """131 documents on one host must not make the single frame.io one wait."""
    other = "https://next.frame.io/r/abc"
    mandates = {**_mandates(), **_mandates(url=other, campaign="c-2")}
    reader = _reader(_Spy())

    reader.read(DOC, mandates=mandates)
    reader.read(other, mandates=mandates)

    assert reader.waits == []  # type: ignore[attr-defined]


def test_an_export_response_is_the_document_however_short_it_is() -> None:
    """The threshold was calibrated on HTML shells and rejected real documents.

    Measured on the second live pass: two genuine exported documents came back at
    396 and 382 characters and were refused by a 400-character floor meant for
    Google's application furniture. An export endpoint has no shell case - it
    returns the document or it refuses - so any non-empty body from one is the
    document.
    """
    short = "Audience: US Only, Males 18-35. No profanity in the first 3 seconds."
    assert len(short) < MIN_USEFUL_CHARS

    result = _reader(_Spy(short)).read(DOC, mandates=_mandates())

    assert result.outcome is ReadOutcome.FETCHED
    assert result.text == short


def test_an_html_response_is_still_held_to_the_shell_threshold() -> None:
    """The other half: a host with no export rule can still answer with a shell."""
    result = _reader(_Spy(SHELL_HTML)).read(PAGE, mandates=_mandates(url=PAGE))
    assert result.outcome is ReadOutcome.TOO_THIN


def test_an_empty_export_is_not_a_document() -> None:
    result = _reader(_Spy("   ")).read(DOC, mandates=_mandates())
    assert result.outcome is ReadOutcome.TOO_THIN


def test_a_401_says_it_needs_an_account_rather_than_failing() -> None:
    """Nothing went wrong. The document exists and is not shared with the world,
    which is the operational answer this whole pass exists to produce."""

    def refuse(url: str, user_agent: str) -> str | None:
        raise ProviderError("Server refused the download", status=401)

    result = _reader(refuse).read(DOC, mandates=_mandates())

    assert result.outcome is ReadOutcome.NEEDS_AN_ACCOUNT
    assert "signed-in person" in result.detail


def test_a_403_is_the_same_answer() -> None:
    def refuse(url: str, user_agent: str) -> str | None:
        raise ProviderError("Forbidden", status=403)

    assert _reader(refuse).read(DOC, mandates=_mandates()).outcome is ReadOutcome.NEEDS_AN_ACCOUNT


def test_a_500_is_still_a_failure() -> None:
    """A server error is a transport problem and a retry may well help, so it must
    not be filed under "needs an account"."""

    def boom(url: str, user_agent: str) -> str | None:
        raise ProviderError("Bad gateway", status=502)

    assert _reader(boom).read(DOC, mandates=_mandates()).outcome is ReadOutcome.FAILED


def test_a_drive_folder_costs_no_request_and_names_the_reason() -> None:
    url = "https://drive.google.com/drive/folders/1AbCdEf"
    spy = _Spy()

    result = _reader(spy).read(url, mandates=_mandates(url=url))

    assert result.outcome is ReadOutcome.NEEDS_A_PERSON
    assert spy.calls == []
    assert "Drive API" in result.detail


def test_the_request_goes_to_the_export_url_not_the_named_one() -> None:
    """And the named URL is what the result reports, so a row can be found again."""
    spy = _Spy()
    result = _reader(spy).read(DOC, mandates=_mandates())

    assert spy.calls[0][0].endswith("/export?format=txt")
    assert result.url == DOC
