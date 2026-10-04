"""Fetch a document a campaign named, and nothing else.

The acting half of ``mandate.py``. That module answers *were we told to*; this one
makes the request, and the only URLs it will request are the ones a
``campaign_external_rulesets`` row names exactly. There is no crawl, no
link-following and no discovery here, by construction rather than by policy: the
reader is handed an index of mandates and asks it about every URL before touching
the network.

**It stops at the text.** The outcome of a successful read is
``RulesetState.FETCHED``, which is *not* in ``COVERING_STATES`` - so RULE COVERAGE
does not move and the campaign stays blocked. Having the bytes is not having read
them, and the two halves cost different amounts: a fetch is one HTTP request, and
turning the text into a ``RulesSpec`` is a model call - about three minutes on the
local ollama. Over the 194 mandated documents that is ten hours against a few
minutes, so the cheap half runs first and answers the question that reshapes the
expensive one: **how many of these documents are readable at all without an
account.**

**robots.txt is not consulted here, and that is a decision rather than an
omission.** A crawler's exclusion file addresses discovery - it tells a machine
which parts of a site it may go looking through. These documents were not
discovered; an advertiser wrote the link into a brief and instructed clippers to
read it before clipping, so the reading is the published purpose of the file.
``docs.google.com/robots.txt`` disallowing ``/document/`` is Google declining to
be indexed, not the advertiser withdrawing an instruction they just gave. The
project's rule is that such a judgement must be *recorded, never inferred* -
``FetchGrant.overrides_robots`` exists for exactly that reason - so it is written
here, in the one place a reader of this module cannot miss it, and
:data:`ROBOTS_POSTURE` is logged on every read so the choice appears in the
record and not only in a docstring.

**Paced per host.** 194 documents, 131 of them on one host, is not something to
issue as fast as a loop can. There is no grant stating a rate here - there is no
grant at all, which is the point - so the reader imposes its own, and the default
is slower than any of the three platform grants. The sleep is injectable for the
reason ``GuardedReader``'s is: a test honouring a real rate would take minutes,
and what is worth asserting is that the wait was asked for.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final
from urllib.parse import urlsplit

from cros.campaign.discovery.web_text import readable_text
from cros.campaign.external_rules.mandate import Mandate, may_read
from cros.campaign.external_rules.representation import text_representation
from cros.core.errors import ProviderError
from cros.core.logging import get_logger

logger = get_logger(__name__)

__all__ = [
    "DEFAULT_REQUESTS_PER_MINUTE",
    "DEFAULT_USER_AGENT",
    "MIN_USEFUL_CHARS",
    "ROBOTS_POSTURE",
    "MandatedReader",
    "ReadOutcome",
    "ReadResult",
]

#: Why ``robots.txt`` is not consulted, in the record rather than only in the
#: module docstring. Logged on every read, so the reasoning travels with the
#: evidence instead of living where only a code reader finds it.
ROBOTS_POSTURE: Final[str] = (
    "not_consulted: the document was named in a brief rather than discovered, "
    "so an exclusion file addressed to crawlers does not describe this request"
)

#: Slower than any of the three platform grants (6/min), because none of these
#: hosts has granted anything and a self-imposed rate should err on the side of
#: the party that did not agree to be read.
DEFAULT_REQUESTS_PER_MINUTE: Final[int] = 4

#: Named, like every grant requires. A request that will not say who is making it
#: is one nobody can ask us to stop.
DEFAULT_USER_AGENT: Final[str] = "CROS-RulesReader/1.0 (+campaign reference materials)"

#: Below this, a "successful" fetch did not return a document. A Google Docs
#: ``/edit`` URL answers with an application shell and a sign-in page is a few
#: hundred characters of furniture, and both would otherwise be stored as though
#: they were the rules. The threshold turns that into a visible outcome rather
#: than a quiet one.
MIN_USEFUL_CHARS: Final[int] = 400


class ReadOutcome(StrEnum):
    """What one attempted read produced.

    ``REFUSED`` and ``ABSENT`` are both "no document", and they are different
    facts: the first means we were never told to read this URL, the second means
    we were and it is not there. Collapsing them would hide a bug in the caller
    behind a property of the web.
    """

    FETCHED = "FETCHED"
    #: The request succeeded and returned too little to be a document - an
    #: application shell, a sign-in page, an error page rendered with a 200.
    #: **Not a failure of the fetch and not a document either**, which is why it
    #: is its own outcome: it is the answer to "is this readable without an
    #: account", and that answer is no.
    TOO_THIN = "TOO_THIN"
    #: 404, or whatever the reader reports as "there is no such page".
    ABSENT = "ABSENT"
    #: The request failed. ``detail`` carries the provider's own sentence.
    FAILED = "FAILED"
    #: ``may_read`` said no. ``detail`` carries its reason.
    REFUSED = "REFUSED"
    #: The document has no text form, so **no request was made**. A Drive folder
    #: is the case: reading it means enumerating it. Distinct from ``TOO_THIN``
    #: because that one is the answer after spending a request and this one is
    #: the answer before - 47 rows on the live base, 47 requests not spent.
    NEEDS_A_PERSON = "NEEDS_A_PERSON"
    #: The host asked who we are: 401 or 403. The document exists and is not
    #: shared with the world, so a signed-in person can read it and no retry can.
    #: **Not ``FAILED``** - nothing went wrong, and the operational question this
    #: whole pass exists to answer is exactly how many land here.
    NEEDS_AN_ACCOUNT = "NEEDS_AN_ACCOUNT"


@dataclass(frozen=True, slots=True)
class ReadResult:
    """One attempted read: what happened, and the text if there is any."""

    url: str
    outcome: ReadOutcome
    detail: str
    mandate: Mandate | None = None
    text: str | None = None

    @property
    def stored(self) -> bool:
        """Whether this produced text worth writing to the row."""
        return self.outcome is ReadOutcome.FETCHED and bool(self.text)


@dataclass
class _HostPace:
    """One host's self-imposed rate, spent in real time.

    Per host rather than globally: 131 documents on ``docs.google.com`` and 1 on
    ``next.frame.io`` should not make the second wait behind the first.
    """

    requests_per_minute: int
    sleep: Callable[[float], None]
    clock: Callable[[], float] = time.monotonic
    _last: dict[str, float] = field(default_factory=dict)

    def wait(self, host: str) -> None:
        gap = 60.0 / self.requests_per_minute
        last = self._last.get(host)
        now = self.clock()
        if last is not None:
            remaining = gap - (now - last)
            if remaining > 0:
                self.sleep(remaining)
        self._last[host] = self.clock()


class MandatedReader:
    """Reads only the documents campaigns named, paced, and stops at the text."""

    def __init__(
        self,
        *,
        fetch: Callable[[str, str], str | None],
        requests_per_minute: int = DEFAULT_REQUESTS_PER_MINUTE,
        user_agent: str = DEFAULT_USER_AGENT,
        sleep: Callable[[float], None] = time.sleep,
        min_useful_chars: int = MIN_USEFUL_CHARS,
    ) -> None:
        #: ``(url, user_agent) -> html``, ``None`` for "there is no such page" -
        #: the same shape ``PageReader`` takes, so the HTTP client the discovery
        #: side already has is reusable without a second fetcher existing.
        self._fetch = fetch
        self._user_agent = user_agent
        self._pace = _HostPace(requests_per_minute=requests_per_minute, sleep=sleep)
        self._min_useful = min_useful_chars

    def read(self, url: str, *, mandates: Mapping[str, Mandate]) -> ReadResult:
        """One document, if a campaign named it.

        The mandate is checked **before** the pacer and before the network, so a
        URL nobody named costs nothing at all - not a wait, and certainly not a
        request.
        """
        decision = may_read(url, mandates=mandates)
        if not decision.allowed:
            logger.info(
                "ruleset_read.refused",
                url=url,
                verdict=decision.verdict.value,
            )
            return ReadResult(url, ReadOutcome.REFUSED, decision.reason, decision.mandate)

        # Which URL actually returns this document's text. The id can only come
        # from the URL that just passed the mandate, so this cannot reach a
        # document nobody named - see ``representation.py``.
        shape = text_representation(url)
        if not shape.fetchable:
            logger.info("ruleset_read.no_text_form", url=url, note=shape.note)
            return ReadResult(url, ReadOutcome.NEEDS_A_PERSON, shape.note, decision.mandate)
        request_url = shape.url
        assert request_url is not None  # fetchable says so

        host = (urlsplit(url).hostname or "").lower()
        self._pace.wait(host)

        logger.info(
            "ruleset_read.requesting",
            url=request_url,
            named_url=url,
            host=host,
            # The consent story on every single request, not once in a README.
            authority=f"mandated by campaign {decision.mandate.campaign_id}"
            if decision.mandate
            else "mandated",
            representation=shape.note,
            robots=ROBOTS_POSTURE,
        )
        try:
            html = self._fetch(request_url, self._user_agent)
        except ProviderError as exc:
            status = exc.context.get("status")
            if status in (401, 403):
                logger.info("ruleset_read.needs_an_account", url=url, status=status)
                return ReadResult(
                    url,
                    ReadOutcome.NEEDS_AN_ACCOUNT,
                    (
                        f"The host answered {status}: this document exists and is not "
                        "shared with the world, so a signed-in person can read it and "
                        "no retry can."
                    ),
                    decision.mandate,
                )
            logger.info("ruleset_read.failed", url=url, error=str(exc))
            return ReadResult(url, ReadOutcome.FAILED, str(exc), decision.mandate)
        # Broad on purpose: the provider's own sentence is the value here, and a
        # reader that let one host's transport error end a pass of 194 would make
        # the other 193 answerable for it.
        except Exception as exc:
            logger.info("ruleset_read.failed", url=url, error=str(exc))
            return ReadResult(url, ReadOutcome.FAILED, str(exc), decision.mandate)

        if html is None:
            return ReadResult(
                url,
                ReadOutcome.ABSENT,
                "The host reports no such page. A document named in a brief and "
                "absent from the web is a question for the advertiser.",
                decision.mandate,
            )

        # An export endpoint already answered with the text. Putting plain prose
        # through an HTML extractor is a parser hunting tags that are not there.
        text = (html if shape.already_text else readable_text(html)).strip()
        # **The thinness check is for HTML shells only.** It was calibrated on
        # Google Docs /edit responses - 233 to 261 characters of application
        # furniture - and on the second live pass it rejected two genuine
        # documents at 396 and 382 characters, which is the threshold doing
        # exactly the harm it was built to prevent. An export endpoint has no
        # shell case: it returns the document or it refuses, so any non-empty
        # body from one is the document.
        floor = 1 if shape.already_text else self._min_useful
        if len(text) < floor:
            return ReadResult(
                url,
                ReadOutcome.TOO_THIN,
                (
                    f"The response carried {len(text)} characters of readable text, "
                    f"under the {floor} a document needs. That is an "
                    "application shell or a sign-in page, not the rules - so this "
                    "document is not readable without an account."
                ),
                decision.mandate,
                text=text or None,
            )

        return ReadResult(
            url,
            ReadOutcome.FETCHED,
            f"{len(text)} characters of readable text.",
            decision.mandate,
            text=text,
        )
