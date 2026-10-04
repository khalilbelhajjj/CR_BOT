"""Whether a campaign told us to read one exact document, as something checkable.

**Why this is not a `FetchGrant`.** ``discovery/consent.py`` answers a different
question and must not be stretched to answer this one. A grant records *what
somebody at a platform agreed to in writing*, evidence included, and it exists to
be producible the day a complaint arrives. Writing a row for ``docs.google.com``
would record a grant nobody at Google ever gave, which would not merely be
untidy - it would make the one table whose entire purpose is to be evidence into
a thing that cannot be trusted as evidence. The project's own rule says it:
*permission to read a clipping site is not permission to read somebody's Drive.*

**And reading these documents is a different act from crawling a site.** A brief
says *Reference materials: Google Docs <link>*, and that link is the campaign's
own instruction to go and read it before clipping. The authority comes from the
advertiser who wrote the brief, not from the host who happens to store the file.
Crawling is *we decided to look*; this is *they told us where the rules are*.

So the authority here is **the row**. A URL is readable because a
``campaign_external_rulesets`` row says this campaign named this exact URL as
governing - and for no other reason.

**The one failure this module may not have is widening into a host allowlist.**
That is the whole difference between a mandate and a grant, and it is the
direction every convenience pushes: match on host and `docs.google.com` becomes
open season; follow a redirect and the destination was never mandated; read a
link found *inside* a mandated document and the advertiser never named it. So:

* the key is **scheme + host + path + query**, with only the fragment dropped,
  and a candidate must match a mandated URL under it **exactly**. Not the host,
  not a prefix. Dropping the query would have been the quiet widening - plenty of
  hosts carry the document id there, and `?id=A` and `?id=B` would become one
  key.
* exact matching is trivially satisfiable in the honest case, because a reader
  takes the URL *from the row*. The check exists to refuse the other direction:
  a redirect target, a link harvested from a document, a hand-typed URL.
* this module **never widens**. There is no prefix mode and no host mode to add
  later; a second document on the same host needs its own row, which is what the
  detector produces anyway.

**What this module deliberately does not answer.** Whether ``robots.txt`` should
be consulted for a mandated document is a separate decision and is not
inferable from here. A crawler's exclusion file addresses discovery; a document
handed over in a brief was not discovered. That argument may well be right and it
is still not this module's to make silently - a reader built on these decisions
must take the robots question explicitly and record which way it went, exactly as
``FetchGrant.overrides_robots`` is recorded rather than inferred.

Nothing here fetches anything. This module answers "were we told to", and it is
pure so that answer can be read on its own months later.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit, urlunsplit

from cros.core.scoring.models import COVERING_STATES, ExternalRuleset, RulesetKind

__all__ = [
    "Mandate",
    "MandateDecision",
    "MandateVerdict",
    "mandate_key",
    "mandates_from",
    "may_read",
]


class MandateVerdict(StrEnum):
    """Whether one URL may be read, and when not, which reason.

    Distinct reasons rather than a boolean, for the reason ``ConsentVerdict`` has
    six: they are fixed in different places by different people. ``NOT_MANDATED``
    is a bug in whatever asked; ``NOT_A_DOCUMENT`` is a person's errand;
    ``ALREADY_READ`` is nothing to do at all.
    """

    ALLOWED = "ALLOWED"
    #: No row names this exact URL. **The default, and not an error** - it is
    #: what a redirect target, a link found inside a document, and a typo all
    #: produce, and every one of those should be refused.
    NOT_MANDATED = "NOT_MANDATED"
    #: The brief presents this as a nicety rather than as governing, so there is
    #: no instruction to act on. Distinct from ``NOT_MANDATED``: the row exists.
    NOT_MANDATORY = "NOT_MANDATORY"
    #: A chat invitation. There is no document behind it, so no fetch can help
    #: and calling this ``NOT_MANDATED`` would imply a retry might.
    NOT_A_DOCUMENT = "NOT_A_DOCUMENT"
    #: Already read. Re-reading would spend a request to learn nothing.
    ALREADY_READ = "ALREADY_READ"
    #: Not something this subsystem will request at all - not HTTPS, or carrying
    #: credentials. Refused before any row is consulted, because a mandate
    #: cannot make a malformed request safe. Same posture as ``UNFETCHABLE``.
    UNFETCHABLE = "UNFETCHABLE"


@dataclass(frozen=True, slots=True)
class Mandate:
    """One document a campaign named, reduced to what the decision needs.

    Carries ``campaign_id`` and ``source_id`` so an allowed read can say which
    row authorised it - the same reason every auto-publish has to name its grant.
    A read whose authority cannot be named afterwards is one nobody can audit.
    """

    campaign_id: str
    source_id: str
    url: str
    kind: RulesetKind
    mandatory: bool
    #: Whether the row's state already covers - i.e. somebody has read it.
    covered: bool


@dataclass(frozen=True, slots=True)
class MandateDecision:
    """The answer, the reason in words, and the row that authorised it."""

    verdict: MandateVerdict
    reason: str
    mandate: Mandate | None = None

    @property
    def allowed(self) -> bool:
        return self.verdict is MandateVerdict.ALLOWED


def mandate_key(url: str) -> str:
    """The exact-match key: scheme + host + path + query, fragment dropped.

    Scheme and host are lower-cased because they are case-insensitive by
    specification. **The path and the query are not touched**, because they are
    case-sensitive and they are where every host puts the document id - a
    normalisation that lower-cased a Google document id would make two different
    documents one key, which is the widening this module exists to prevent.

    The fragment is dropped because it is never sent to the server, so two URLs
    differing only there request the same bytes.
    """
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    port = f":{parts.port}" if parts.port else ""
    return urlunsplit((parts.scheme.lower(), host + port, parts.path, parts.query, ""))


def mandates_from(
    rulesets: Iterable[tuple[str, ExternalRuleset]],
) -> dict[str, Mandate]:
    """Index ``(campaign_id, ruleset)`` pairs by :func:`mandate_key`.

    A ``ExternalRuleset`` with no ``url`` is **absent from the result**, not
    mapped to anything: a label read out of block text is a document a person has
    to go and find, and there is nothing for a reader to request. Those are the
    121 rows on the live base that no fetcher can help with, and silently giving
    them a key would hide that.

    When two campaigns name the same document, the last one wins the key and that
    is harmless: the decision only has to establish that *some* campaign mandated
    the URL. The row named in the decision is then one of the campaigns that did,
    which is all an audit line needs.
    """
    out: dict[str, Mandate] = {}
    for campaign_id, ruleset in rulesets:
        if not ruleset.url:
            continue
        out[mandate_key(ruleset.url)] = Mandate(
            campaign_id=campaign_id,
            source_id=ruleset.source_id,
            url=ruleset.url,
            kind=ruleset.kind,
            mandatory=ruleset.mandatory,
            covered=ruleset.state in COVERING_STATES,
        )
    return out


def may_read(url: str, *, mandates: Mapping[str, Mandate]) -> MandateDecision:
    """Whether a campaign told us to read this exact URL, and if not, why not.

    ``mandates`` is keyed by :func:`mandate_key` so a caller holding hundreds
    answers about one URL without searching - the same shape ``may_fetch`` takes
    its grants in.
    """
    parts = urlsplit(url.strip())
    if parts.scheme.lower() != "https":
        return MandateDecision(
            MandateVerdict.UNFETCHABLE,
            f"Only https is read automatically, and this is {parts.scheme or 'no scheme'}.",
        )
    if parts.username or parts.password:
        return MandateDecision(
            MandateVerdict.UNFETCHABLE,
            "A URL carrying credentials is not a document somebody published, whatever named it.",
        )

    mandate = mandates.get(mandate_key(url))
    if mandate is None:
        return MandateDecision(
            MandateVerdict.NOT_MANDATED,
            (
                "No campaign on file names this exact URL as governing, so CROS does "
                "not read it. Being on the same host as a document some campaign did "
                "name is not permission - that is the difference between a mandate "
                "and an allowlist."
            ),
        )

    if not mandate.mandatory:
        return MandateDecision(
            MandateVerdict.NOT_MANDATORY,
            (
                "The brief presents this as a nicety rather than as governing, so "
                "there is no instruction to read it."
            ),
            mandate,
        )

    if mandate.kind is RulesetKind.CHAT:
        return MandateDecision(
            MandateVerdict.NOT_A_DOCUMENT,
            (
                "This is a chat invitation. There is no document behind it to read "
                "over HTTP, so a person has to go and look - and it must never be "
                "made fetchable to appear solved."
            ),
            mandate,
        )

    if mandate.covered:
        return MandateDecision(
            MandateVerdict.ALREADY_READ,
            "This document has been read; its constraints are already on the row.",
            mandate,
        )

    return MandateDecision(
        MandateVerdict.ALLOWED,
        (
            f"Campaign {mandate.campaign_id} names this URL as governing "
            f"(ruleset {mandate.source_id})."
        ),
        mandate,
    )
