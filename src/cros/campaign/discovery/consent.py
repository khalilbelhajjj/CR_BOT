"""Written consent to read a platform automatically, as something checkable.

**Why this module exists.** Campaign discovery is the one part of CROS that
never became automatic, and the reason was researched rather than assumed
(2026-08-27): the platforms that list clipping campaigns have no discovery
endpoint, and their terms forbid reading the pages by machine *"without our
written consent"*. That clause is not only a prohibition. It names the thing
that lifts it, and it makes consent a fact about the world rather than a
setting: somebody at the platform said yes, in writing, on a date, to a
described scope.

So this is not a feature flag. ``CROS_DISCOVERY_ENABLED=true`` would be a
person's memory of a conversation, encoded where nobody can check it, and the
day it mattered - a complaint, an account suspension, a lawyer's letter - the
system could not say who had agreed to what. A :class:`FetchGrant` is the
record of the agreement, evidence included, and every automated request is
checked against one.

**Four properties, and each one is a refusal somewhere below.**

*Default deny.* A domain with no grant is not fetched. This is the state every
platform is in until somebody records otherwise, and it is why turning this
subsystem on cannot happen by accident.

*The scope binds us, not only them.* The grant records the constraints the
operator offered when asking - public pages only, a rate limit, a named
user-agent - because those are what the platform evaluated. A grant obtained by
promising 30 requests an hour does not authorise 3,000, and the promise is
therefore in the record and enforced from it. This is the part a permission
system usually gets backwards: it checks what we are allowed and forgets what
we undertook.

*Consent expires and can be withdrawn.* Both are ordinary. A grant carries an
optional end date and a revocation, and a fetch after either is refused with
the reason rather than quietly attempted.

*``robots.txt`` still applies unless the grant says otherwise.* A site's
``robots.txt`` and a lawyer's email are both instructions from the same
organisation, and when they disagree the newer, more specific, human one wins -
but only if somebody says so explicitly, because "we assumed the email
superseded the file" is exactly the reasoning nobody wants to explain
afterwards. So :attr:`FetchGrant.overrides_robots` is recorded, not inferred.

Nothing here fetches anything. This module answers "may we", and
``listing_source.py`` is what acts on the answer - the same split as the gates
and the pipeline, for the same reason: the decision is worth reading on its own
months later.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from typing import Final
from urllib.parse import urlsplit

#: What a grant may never be recorded without. A consent record whose evidence
#: is "the operator remembers being told yes" is the thing this module exists
#: to replace, so the field is required and its emptiness is a refusal at the
#: point of recording rather than a surprise at the point of being asked.
MIN_EVIDENCE_CHARS: Final[int] = 8

#: The ceiling on what any grant may authorise, whatever it says. A platform
#: that wrote "no rate limit" was being generous rather than issuing an
#: instruction to hammer them, and a bug in our own arithmetic should not be
#: able to produce a thousand requests a minute against somebody who did us a
#: favour. Stated here rather than in a policy file because it is not a tuning
#: knob: it is the point past which a grant stops being the reason and our own
#: restraint has to be.
MAX_REQUESTS_PER_MINUTE: Final[int] = 60


class ConsentVerdict(StrEnum):
    """Whether one URL may be fetched, and when not, which reason.

    Distinct reasons rather than a boolean, because they are fixed in different
    places by different people: a missing grant is a conversation with the
    platform, an out-of-scope path is a configuration mistake of ours, an
    expired grant is a renewal, and a revoked one is a decision that should not
    be undone by editing a config file.
    """

    ALLOWED = "ALLOWED"
    #: Nobody has recorded consent for this host. The default, and not an error.
    NO_GRANT = "NO_GRANT"
    #: There is a grant and this path is not inside what it covers.
    OUT_OF_SCOPE = "OUT_OF_SCOPE"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"
    #: The URL itself is not something this subsystem will fetch at all -
    #: not HTTPS, or carrying credentials. Refused before any grant is consulted,
    #: because a grant cannot make a malformed request safe.
    UNFETCHABLE = "UNFETCHABLE"


@dataclass(frozen=True, slots=True)
class ConsentDecision:
    """The verdict and the sentence a human reads when it is not ``ALLOWED``."""

    verdict: ConsentVerdict
    reason: str
    #: The grant that was applied, when one was. Carried so the caller can obey
    #: the rate limit and send the user-agent that was promised without looking
    #: the grant up a second time and possibly finding a different one.
    grant: FetchGrant | None = None

    @property
    def allowed(self) -> bool:
        return self.verdict is ConsentVerdict.ALLOWED


@dataclass(frozen=True, slots=True)
class FetchGrant:
    """One platform's written permission to read it by machine.

    Everything here is transcribed from correspondence rather than decided by
    CROS. That is the point: a person reads the reply, records what it says, and
    the system afterwards can only do what the record allows.
    """

    #: The host the consent covers, lower-cased and without a port. Subdomains
    #: are **not** included: consent to read ``whop.com`` is not consent to read
    #: ``api.whop.com``, and a permission system that widens a grant on its own
    #: is not recording what was agreed. Record each host that was agreed.
    domain: str
    #: Who granted it, in enough detail to find them again - a name, a role, an
    #: address. "Support" is not a grantor; "legal@example.com, 2026-08-30" is.
    granted_by: str
    granted_on: date
    #: Where the written consent can be read: a message id, an archived thread,
    #: a signed document in the operator's files. Checked for length only - no
    #: system can verify the evidence, and pretending to would be worse than
    #: requiring a human to put something real here.
    evidence: str
    #: Path prefixes the consent covers, and the reason this is not optional:
    #: permission to read a public campaign listing is not permission to read
    #: every page of a site, and the narrow reading is the one that was granted.
    #: ``("/",)`` is a whole-site grant, and has to be written out to be meant.
    scope_prefixes: tuple[str, ...]
    #: What the operator undertook when asking. The platform evaluated *this*,
    #: so this is what binds.
    requests_per_minute: int
    #: Named, so the platform can identify and contact the client reading them.
    #: An automated reader that will not say who it is has not been authorised
    #: by anybody, whatever a record claims.
    user_agent: str
    #: ``None`` is consent with no stated end. Recorded as an absence rather
    #: than as a distant date, so nobody reads a made-up expiry as a real one.
    expires_on: date | None = None
    revoked_at: datetime | None = None
    revoked_reason: str | None = None
    #: Whether the written consent supersedes the site's ``robots.txt``. False
    #: by default and never inferred: see this module's docstring.
    overrides_robots: bool = False
    #: Anything else worth keeping from the correspondence, verbatim.
    notes: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.domain or self.domain != self.domain.strip().lower():
            raise ValueError(
                f"a grant's domain must be lower-case and trimmed, got {self.domain!r}"
            )
        if ":" in self.domain or "/" in self.domain:
            raise ValueError(f"a grant covers a host, not a URL or a port, got {self.domain!r}")
        if not self.granted_by.strip():
            raise ValueError("a grant must name who granted it")
        if len(self.evidence.strip()) < MIN_EVIDENCE_CHARS:
            raise ValueError(
                "a grant must say where its written consent can be read; "
                f"{MIN_EVIDENCE_CHARS} characters is the floor and this is "
                f"{len(self.evidence.strip())}"
            )
        if not self.scope_prefixes:
            raise ValueError(
                "a grant must state which paths it covers; a whole-site grant is "
                'written ("/",) so that it is a thing somebody decided'
            )
        if any(not prefix.startswith("/") for prefix in self.scope_prefixes):
            raise ValueError(
                f"every scope prefix is a path beginning with /, got {self.scope_prefixes}"
            )
        if not 1 <= self.requests_per_minute <= MAX_REQUESTS_PER_MINUTE:
            raise ValueError(
                f"requests_per_minute must be between 1 and {MAX_REQUESTS_PER_MINUTE}, "
                f"got {self.requests_per_minute}"
            )
        if not self.user_agent.strip():
            raise ValueError(
                "a grant must name the user-agent the platform will see; an "
                "automated reader that will not identify itself is not an "
                "authorised one whatever this record says"
            )
        if self.expires_on is not None and self.expires_on < self.granted_on:
            raise ValueError(
                f"a grant cannot expire ({self.expires_on}) before it was made ({self.granted_on})"
            )

    @property
    def live(self) -> bool:
        """Whether the grant is still in force *ignoring the date*.

        Revocation only. Expiry needs a clock and this is a value; asking for
        "is it live" without saying when would answer a different question from
        the one every caller means.
        """
        return self.revoked_at is None

    def covers(self, path: str) -> bool:
        """Whether ``path`` is inside the granted scope."""
        return any(path.startswith(prefix) for prefix in self.scope_prefixes)


def may_fetch(url: str, *, grants: dict[str, FetchGrant], now: datetime) -> ConsentDecision:
    """Whether this URL may be read by machine, and if not, why not.

    ``grants`` is keyed by host, which is how a caller holding several of them
    asks about one URL without searching. A host that is not a key is a host
    nobody has recorded consent for - the ordinary case, and a ``NO_GRANT``
    rather than a failure.
    """
    parts = urlsplit(url)
    if parts.scheme != "https":
        return ConsentDecision(
            ConsentVerdict.UNFETCHABLE,
            f"Only https is read automatically, and this is {parts.scheme or 'no scheme'}.",
        )
    if parts.username or parts.password:
        return ConsentDecision(
            ConsentVerdict.UNFETCHABLE,
            "A URL carrying credentials is not a public page, whatever the grant says.",
        )

    host = (parts.hostname or "").lower()
    grant = grants.get(host)
    if grant is None:
        return ConsentDecision(
            ConsentVerdict.NO_GRANT,
            (
                f"Nobody has recorded written consent to read {host or 'this host'} "
                "automatically, so CROS does not. That is the default state of every "
                "platform and it is fixed by asking them, not by configuration."
            ),
        )

    if grant.revoked_at is not None:
        return ConsentDecision(
            ConsentVerdict.REVOKED,
            (
                f"Consent for {host} was withdrawn on {grant.revoked_at.date()}"
                + (f": {grant.revoked_reason}" if grant.revoked_reason else ".")
            ),
            grant,
        )

    if grant.expires_on is not None and now.date() > grant.expires_on:
        return ConsentDecision(
            ConsentVerdict.EXPIRED,
            (
                f"Consent for {host} ran to {grant.expires_on} and today is "
                f"{now.date()}. An expired grant is renewed by asking again, and "
                "reading on in the meantime is reading without consent."
            ),
            grant,
        )

    path = parts.path or "/"
    if not grant.covers(path):
        return ConsentDecision(
            ConsentVerdict.OUT_OF_SCOPE,
            (
                f"{host} granted {', '.join(grant.scope_prefixes)} and this asks for "
                f"{path}. Permission to read a listing is not permission to read a site."
            ),
            grant,
        )

    return ConsentDecision(
        ConsentVerdict.ALLOWED,
        (
            f"{grant.granted_by} granted this on {grant.granted_on}; "
            f"{grant.requests_per_minute}/min as {grant.user_agent}."
        ),
        grant,
    )
