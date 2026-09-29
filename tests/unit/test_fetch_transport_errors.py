"""A connection that fails costs one page, not the sweep that was reading it.

``GuardedReader.read`` promises ``None`` for "every refusal and every failure",
and every caller is written to that promise: a listing poll, a site sweep and the
re-fetch pass all step to the next campaign on ``None``. The promise is kept by
catching ``CrosError``, which is the vocabulary the fetcher raises in - for HTTP
statuses, for redirects, for a body over the ceiling.

It was not the vocabulary the *transport* raises in. A reset connection, a
refused one or a DNS failure surfaced as a raw ``httpx`` exception, walked past
the ``except CrosError``, and came out of whatever was walking the pages. Found
on 2026-09-29 by a re-fetch pass over real campaigns: clipping.net reset the
connection on the first page and the traceback came out of the CLI. The same hole
was under ``scrape_sites`` and ``poll_listings``, which walk many more pages.
"""

from __future__ import annotations

from datetime import date

import httpx
import pytest

from cros.campaign.discovery.consent import FetchGrant
from cros.campaign.discovery.guarded_read import GuardedReader, PageReader
from cros.core.errors import CrosError, ProviderError
from cros.core.ports.media_fetch import FetchRequest
from cros.infrastructure.media import HttpMediaFetcher
from cros.infrastructure.media.page_reader import HttpPageReader

pytestmark = pytest.mark.unit

PUBLIC = "93.184.216.34"
URL = "https://board.example/c/one"


def _resolver(address: str = PUBLIC):
    def resolve(host: str, port: int, **_: object) -> list[tuple]:
        return [(2, 1, 6, "", (address, port))]

    return resolve


def _failing_client(exc: httpx.HTTPError) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def _grant() -> FetchGrant:
    return FetchGrant(
        domain="board.example",
        granted_by="the fixture",
        granted_on=date(2026, 1, 1),
        evidence="tests/unit/test_fetch_transport_errors.py",
        scope_prefixes=("/",),
        requests_per_minute=60,
        user_agent="CROS/1.0 (test)",
        overrides_robots=True,
    )


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("connection reset by peer"),
        httpx.ConnectTimeout("timed out"),
        httpx.ReadError("the host went away mid-body"),
    ],
    ids=["reset", "timeout", "read-error"],
)
class TestTheTransportSpeaksThePortsVocabulary:
    def test_a_failed_connection_is_a_provider_error(self, failure: httpx.HTTPError) -> None:
        """Not an ``httpx`` exception: everything else this port raises is a
        ``ProviderError``, and a caller cannot be asked to know both."""
        fetcher = HttpMediaFetcher(client=_failing_client(failure), resolver=_resolver())

        with pytest.raises(ProviderError):
            fetcher.fetch(FetchRequest(url=URL))

    def test_the_guarded_reader_answers_none_as_it_promises(self, failure: httpx.HTTPError) -> None:
        """The property that actually matters, end to end. ``None`` is what a
        sweep steps over; an exception is what ends it."""
        reader = GuardedReader(
            grants=(_grant(),),
            reader=PageReader(
                HttpPageReader(
                    HttpMediaFetcher(client=_failing_client(failure), resolver=_resolver())
                )
            ),
        )

        assert reader.read(URL) is None

    def test_the_error_says_which_url_and_which_failure(self, failure: httpx.HTTPError) -> None:
        """A pass over eighty campaigns that logs eighty identical lines has not
        told anybody which page the platform dropped."""
        fetcher = HttpMediaFetcher(client=_failing_client(failure), resolver=_resolver())

        with pytest.raises(CrosError) as raised:
            fetcher.fetch(FetchRequest(url=URL))

        assert raised.value.context.get("url") == URL
        assert raised.value.context.get("error") == type(failure).__name__
