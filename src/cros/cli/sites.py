"""Inspect and check the clipping-site registry (SPEC 16.1).

    python -m cros.cli.sites                   # what is declared, and may it be read
    python -m cros.cli.sites --check vyro      # run one site's selectors, live
    python -m cros.cli.sites --check-file vyro page.html   # ... against a saved page
    python -m cros.cli.sites --sweep           # ingest from every permitted site

**Why ``--check`` exists at all.** A site declaration is four CSS selectors
written by a person looking at a browser's inspector, and a selector is wrong in
a way nothing else in this system can notice: the sweep finds no campaigns, and
"no campaigns today" is also what a quiet market looks like. So this prints the
counts and the first few entries, and the difference between "the container
selector matched 0 blocks" and "20 blocks, none with a link" is on the screen.

**There is a third answer and it is not a selector.** A listing drawn by
JavaScript arrives as an application shell - a large document whose every link
is a bundle - and no selector written against it can ever match. That is named
on the screen too, because the repair is a renderer or nothing, and sending
somebody to an inspector to hunt for markup that is not in the file is the one
way this command can waste an afternoon.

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
from cros.campaign.discovery.sites import (
    ClippingSiteScraper,
    flight_payload,
    looks_client_rendered,
    site,
)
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
        if scraper.needs_javascript:
            # Ahead of consent deliberately. A grant on a listing no fetch can
            # see is still worth having and still not enough, and printing
            # READABLE for it would be the one word this command must not get
            # wrong.
            mark = "needs JS"
        elif scraper.site_id in permitted:
            mark = "READABLE"
        else:
            mark = "no consent"
        detail = "detail pages" if scraper.reads_detail_pages else "listing only"
        print(f"  {scraper.site_id:<12} {mark:<11} {scraper.domain:<22} ({detail})")
        print(f"  {'':<12} {scraper.listing_url}")

    rendered = [s for s in scrapers if s.needs_javascript]
    if rendered:
        print()
        print(f"{len(rendered)} site(s) draw their listing with JavaScript and are never fetched.")
        print("A grant does not help: the campaigns are not in the document. Reading")
        print("them needs a renderer. See the note on each entry in site_catalog.py.")

    unpermitted = [s for s in scrapers if s.site_id not in permitted and not s.needs_javascript]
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
    if scraper.needs_javascript:
        # Refused here rather than after the fetch, for the reason the sweep
        # refuses: the request is drawn against a rate limit this project
        # promised a platform, and this one would buy a known answer.
        print(
            f"Nothing was fetched: {scraper.site_id} is declared as drawing its listing",
            file=sys.stderr,
        )
        print("with JavaScript, so the document a fetch receives has no campaigns", file=sys.stderr)
        print("in it to find.", file=sys.stderr)
        print(file=sys.stderr)
        print(
            "To re-check whether the site is still like that, save the page from", file=sys.stderr
        )
        print("a browser and run the selectors against the file:", file=sys.stderr)
        print(f"  python -m cros.cli.sites --check-file {site_id} listing.html", file=sys.stderr)
        return 2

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
        streamed = flight_payload(html)
        if streamed:
            # Checked before the shell verdict, because a page can be both -
            # contentrewards.com is - and of the two answers this is the one
            # that means the campaigns are reachable today.
            print(f"Found no campaigns, but this page streams {len(streamed):,} characters of")
            print("server-component data inside its scripts, and campaigns are often in it.")
            print("A CSS selector cannot see in there. Look before concluding the site")
            print("is unreadable - grep the payload for a title you can see in a browser:")
            print()
            print("  from cros.campaign.discovery.sites import flight_payload")
            print()
            print("If they are in there, override entries() on the declaration and read")
            print("ids and titles from it - never a rate. See ContentRewards for the shape.")
            return 1
        if looks_client_rendered(html):
            # The repair here is not a selector, so do not send anybody to an
            # inspector to look for markup that is not in the file.
            print("Found no campaigns, and this document looks like an application shell:")
            print("a large page whose every link goes to a bundle. The campaigns are drawn")
            print("after it loads, so no selector can reach them and no grant helps.")
            print()
            print("If that is what this site is, declare it: needs_javascript = True on")
            print(f"{type(scraper).__name__} in campaign/discovery/site_catalog.py, with a")
            print("note saying what was seen and when.")
            return 1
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
    _show(ingested)
    if ingested:
        print("Each one is at DISCOVERED and has cost nothing. Parsing a brief spends")
        print("money, so it is a separate step you ask for:")
        print("  python -m cros.cli.score --campaign <id>")
    return 0


def _show(campaign_ids: Sequence[str]) -> None:
    """The campaigns a sweep brought in, as something a person can choose from.

    A list of uuids is a true and useless answer: it says a sweep worked and
    nothing about whether any of it is worth the work. The figures below are
    the listing's own - what it pays, how much of the pool is gone, where it
    posts - and reading them costs nothing, which is the whole point. The
    campaign that gets parsed should be one somebody picked.

    **None of it has been decided upon.** These are the site's claims, carried
    on the row as ``listing.*`` and printed as they were given. What CROS
    thinks a campaign is worth comes from the parser and the score, after a
    human asks for one.
    """
    import uuid as _uuid

    from cros.infrastructure.postgres.models import Campaign
    from cros.infrastructure.postgres.session import session_scope

    if not campaign_ids:
        return
    with session_scope() as session:
        for campaign_id in campaign_ids:
            row = session.get(Campaign, _uuid.UUID(campaign_id))
            if row is None:  # pragma: no cover - ingested and then deleted
                continue
            extra = dict(row.extra or {})
            facts = {k[len("listing.") :]: v for k, v in extra.items() if k.startswith("listing.")}
            print()
            print(f"  {row.title}")
            print(f"    {row.url}")
            if facts:
                # One line, because thirteen labelled lines per campaign is a
                # wall nobody reads, and the rate has to be findable at a
                # glance across twenty-five of them.
                print("    " + "  ".join(f"{label} {value}" for label, value in facts.items()))
            print(f"    {row.id}")
    print()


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
