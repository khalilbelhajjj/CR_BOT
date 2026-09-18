"""Inspect and check the clipping-site registry (SPEC 16.1).

    python -m cros.cli.sites                   # what is declared, and may it be read
    python -m cros.cli.sites --check whop      # run one site's selectors, live
    python -m cros.cli.sites --check-file whop page.html   # ... against a saved page
    python -m cros.cli.sites --sweep           # ingest from every permitted site

**Why ``--check`` exists at all.** A site declaration is four CSS selectors
written by a person looking at a browser's inspector, and a selector is wrong in
a way nothing else in this system can notice: the sweep finds no campaigns, and
"no campaigns today" is also what a quiet market looks like. So this prints the
counts and the first few entries, and the difference between "the container
selector matched 0 blocks" and "20 blocks, none with a link" is on the screen.

**``--check-file`` needs no consent, and that is the point.** Save the listing
from a browser, run the selectors against the file, and iterate until they are
right *before* asking the platform for anything. Nothing is fetched, so nothing
needs permission. ``--check`` does fetch, and therefore refuses without a live
grant like every other automated read in this system.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from cros.campaign.discovery import registered_sites
from cros.campaign.discovery.guarded_read import PageReader
from cros.campaign.discovery.site_source import SiteScrapeSource
from cros.campaign.discovery.sites import ClippingSiteScraper, site
from cros.core.errors import CrosError
from cros.core.logging import configure_logging
from cros.infrastructure.media.http_fetcher import HttpMediaFetcher
from cros.infrastructure.media.page_reader import HttpPageReader

#: How many entries a check prints. Enough to see the shape, few enough to read.
PREVIEW = 5


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    configure_logging()

    try:
        if args.check_file:
            return _check_file(args.check_file[0], Path(args.check_file[1]))
        if args.check:
            return _check_live(args.check)
        if args.sweep:
            return _sweep()
        return _list()
    except CrosError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _list() -> int:
    """Every declared site, and whether consent covers it."""
    from cros.infrastructure.postgres.consent import consent_store
    from cros.infrastructure.postgres.session import session_scope

    scrapers = registered_sites()
    if not scrapers:
        print("No clipping sites are declared. Add one to campaign/discovery/site_catalog.py.")
        return 0

    with session_scope() as session:
        grants = consent_store.grants(session)
    source = _source(grants)
    permitted = {s.site_id for s in source.permitted_sites()}

    print(f"{len(scrapers)} site(s) declared:\n")
    for scraper in scrapers:
        mark = "READABLE" if scraper.site_id in permitted else "no consent"
        detail = "detail pages" if scraper.reads_detail_pages else "listing only"
        print(f"  {scraper.site_id:<12} {mark:<11} {scraper.domain:<22} ({detail})")
        print(f"  {'':<12} {scraper.listing_url}")

    unpermitted = [s for s in scrapers if s.site_id not in permitted]
    if unpermitted:
        print(
            f"\n{len(unpermitted)} site(s) have no live written consent and are never "
            "fetched.\nThat is fixed by asking the platform and recording the reply:\n"
            "  python -m cros.cli.discover --grant --domain <host> ..."
        )
    return 0


def _check_live(site_id: str) -> int:
    """Fetch one listing under its grant and run its selectors on it."""
    from cros.infrastructure.postgres.consent import consent_store
    from cros.infrastructure.postgres.session import session_scope

    scraper = site(site_id)
    with session_scope() as session:
        grants = consent_store.grants(session)

    source = _source(grants)
    if scraper.site_id not in {s.site_id for s in source.permitted_sites()}:
        print(
            f"Nothing was fetched: no live written consent covers {scraper.domain}.\n"
            "Check the selectors against a saved copy of the page instead - it needs\n"
            "no permission because it makes no request:\n"
            f"  python -m cros.cli.sites --check-file {site_id} listing.html",
            file=sys.stderr,
        )
        return 2

    # Through the source's own gate, so this check obeys the same consent,
    # robots and rate limit the sweep does. See ``read_listing``.
    html = source.read_listing(scraper)
    if html is None:
        print(
            f"{scraper.listing_url} could not be read. The log line above says which "
            "of consent, robots.txt or the request itself refused.",
            file=sys.stderr,
        )
        return 1
    return _report(scraper, html)


def _check_file(site_id: str, path: Path) -> int:
    """Run one site's selectors against a saved page. Fetches nothing."""
    scraper = site(site_id)
    if not path.is_file():
        print(f"error: no such file: {path}", file=sys.stderr)
        return 2
    return _report(scraper, path.read_text(encoding="utf-8", errors="replace"))


def _report(scraper: ClippingSiteScraper, html: str) -> int:
    """What the selectors found, and what to change when the answer is nothing."""
    entries = scraper.entries(html)
    print(f"{scraper.name} ({scraper.site_id}) - {len(html):,} characters of HTML")
    print(f"  container:   {scraper.selectors.container}")
    print(f"  title:       {scraper.selectors.title}")
    print(f"  link:        {scraper.selectors.link}")
    print(f"  description: {scraper.selectors.description or '(none)'}")
    print()

    if not entries:
        print(
            "Found no campaigns. The log line above says whether the container\n"
            "selector matched nothing at all, or matched blocks that had no usable\n"
            "title and link inside them - those are different repairs."
        )
        return 1

    print(f"Found {len(entries)} campaign(s). First {min(PREVIEW, len(entries))}:\n")
    for entry in entries[:PREVIEW]:
        print(f"  {entry.title}")
        print(f"    {entry.url}")
        if entry.description:
            blurb = entry.description[:120]
            print(f"    {blurb}{'...' if len(entry.description) > 120 else ''}")
        print()

    if not scraper.reads_detail_pages:
        thin = [e for e in entries if not e.has_brief]
        if thin:
            print(
                f"{len(thin)} of them carry no description. This site is declared as\n"
                "listing-only, so a campaign with no blurb has no brief to parse and\n"
                "will be skipped by the sweep."
            )
    return 0


def _sweep() -> int:
    """Run the real sweep now, in this process, and say what it ingested."""
    from cros.infrastructure.workers.discovery_tasks import scrape_sites

    result = scrape_sites()
    ingested = result["ingested"]
    print(
        f"Swept {len(result['permitted'])} of {len(result['sites'])} site(s): "
        f"{len(ingested)} new, {result['duplicates']} already on file, "
        f"{result['failures']} failed."
    )
    if not result["permitted"]:
        print(
            "\nNothing was read: no live written consent covers any declared site.\n"
            "That is the state this ships in, not a fault."
        )
    for campaign_id in ingested:
        print(f"  {campaign_id}")
    if ingested:
        print(
            "\nEach one is at DISCOVERED and has cost nothing. Parsing a brief spends\n"
            "money, so it is a separate step you ask for:\n"
            "  python -m cros.cli.score --campaign <id>"
        )
    return 0


def _source(grants: Sequence[object]) -> SiteScrapeSource:
    return SiteScrapeSource(
        grants=grants,  # type: ignore[arg-type]
        reader=PageReader(HttpPageReader(HttpMediaFetcher())),
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.sites",
        description="Inspect and check the clipping-site registry.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--check",
        metavar="SITE_ID",
        help="fetch this site's listing under its grant and run its selectors",
    )
    group.add_argument(
        "--check-file",
        nargs=2,
        metavar=("SITE_ID", "PATH"),
        help="run this site's selectors against a saved HTML file; fetches nothing",
    )
    group.add_argument(
        "--sweep",
        action="store_true",
        help="ingest from every permitted site now, in this process",
    )
    return parser


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
