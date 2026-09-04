"""What the site itself says a machine may read.

``robots.txt`` and a lawyer's email are instructions from the same organisation
arriving by different doors, and the interesting case is when they disagree: the
file says ``Disallow: /discover/search/`` and the reply says "yes, go ahead".
CROS resolves that the way it resolves every other conflict of authority - the
narrow, older, machine-readable instruction wins unless a human explicitly
recorded that the newer one supersedes it. See
:attr:`~cros.campaign.discovery.consent.FetchGrant.overrides_robots`; this
module only answers what the file says.

**The file is fetched by the same guarded client as everything else.** It is a
URL on the public internet, which makes it exactly as much of an SSRF surface as
any other, and a robots checker that fetched it with a plain HTTP client would
be the one request in the subsystem that skipped every protection the rest of it
has.

**A file that cannot be read is a refusal, not a permission.** The convention on
the open web is that a missing ``robots.txt`` means "no restrictions", and that
convention is right for a crawler and wrong here: this system reads a platform
under a specific consent, and a timeout is not evidence of anything. So a
network failure disallows and says why, and the operator sees a source that
fetched nothing rather than a source that fetched everything.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final, Protocol
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from cros.core.logging import get_logger

logger = get_logger(__name__)

#: A robots.txt larger than this is not a robots.txt. The largest real ones run
#: to a few tens of kilobytes; this is generous and still bounded.
MAX_ROBOTS_BYTES: Final[int] = 512 * 1024


class RobotsReader(Protocol):
    """Fetches ``robots.txt`` for one origin, or returns ``None``.

    A protocol rather than a concrete client so that the decision below can be
    tested without a network, and so that the fetch goes through whatever
    guarded client the caller already has rather than a second one this module
    would otherwise have to build and secure.
    """

    def read(self, robots_url: str) -> str | None: ...


@dataclass(frozen=True, slots=True)
class RobotsVerdict:
    allowed: bool
    reason: str


@dataclass
class RobotsCache:
    """One ``robots.txt`` per origin, read once per run.

    Per run rather than for ever: a long-lived cache would let a site withdraw
    permission in the file and go on being read for as long as the process
    lived, and this process is a Celery worker that lives for weeks. Per run is
    also the honest reading of a rate-limit promise - one extra request per
    origin per sweep, not one per page.
    """

    reader: RobotsReader
    _parsers: dict[str, RobotFileParser | None] = field(default_factory=dict)
    _failures: dict[str, str] = field(default_factory=dict)

    def allows(self, url: str, *, user_agent: str) -> RobotsVerdict:
        """Whether ``robots.txt`` permits ``user_agent`` to fetch ``url``."""
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        parser = self._parser_for(origin)

        if parser is None:
            failure = self._failures.get(origin)
            if failure is not None:
                return RobotsVerdict(
                    False,
                    (
                        f"{parts.netloc}'s robots.txt could not be read ({failure}), and "
                        "an unreadable file is not a permission: a timeout is evidence of "
                        "nothing. Nothing was fetched from this host."
                    ),
                )
            # Read successfully and empty, or 404 handled by the reader as an
            # empty document. An empty robots.txt genuinely does allow
            # everything, and that is a statement the site made.
            return RobotsVerdict(True, f"{parts.netloc} publishes no restrictions.")

        if parser.can_fetch(user_agent, url):
            return RobotsVerdict(True, f"{parts.netloc}'s robots.txt permits {parts.path or '/'}.")
        return RobotsVerdict(
            False,
            (
                f"{parts.netloc}'s robots.txt disallows {parts.path or '/'} for "
                f"{user_agent}. Written consent can supersede this, and the grant has "
                "to say so: record it with --overrides-robots, or leave the path alone."
            ),
        )

    def _parser_for(self, origin: str) -> RobotFileParser | None:
        if origin in self._parsers:
            return self._parsers[origin]

        parser: RobotFileParser | None = None
        try:
            body = self.reader.read(f"{origin}/robots.txt")
        except Exception as exc:  # every failure here has the same answer
            self._failures[origin] = type(exc).__name__
            logger.warning("robots.unreadable", origin=origin, error=str(exc))
        else:
            if body is None:
                # The reader's way of saying "there is no such file", which is
                # the one case the web's convention and this module agree on.
                parser = None
            elif body.strip():
                parser = RobotFileParser()
                parser.parse(body[:MAX_ROBOTS_BYTES].splitlines())

        self._parsers[origin] = parser
        return parser
