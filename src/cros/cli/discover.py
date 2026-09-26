"""Record a platform's written consent, and read its listings under it.

    python -m cros.cli.discover --show                 what is on file, and what it allows
    python -m cros.cli.discover --grant DOMAIN ...     write down what a platform agreed to
    python -m cros.cli.discover --revoke DOMAIN --reason "..."
    python -m cros.cli.discover --plan DOMAIN --listing URL --pattern REGEX
    python -m cros.cli.discover --unplan URL
    python -m cros.cli.discover --check                what a sweep would fetch, fetching nothing
    python -m cros.cli.discover --sweep                read the listings, ingest what is there
    python -m cros.cli.discover --retitle              trim site names off titles on file
    python -m cros.cli.discover --retitle --write      ... and keep the trimmed titles

**Start with ``--show``.** With no grant on file, every other command that
reaches the network refuses, and ``--show`` is what says so in one screen rather
than one error at a time. That is also the state this system ships in: campaign
discovery is manual until somebody records a permission, and manual is a
legitimate place to stay.

**``--grant`` is transcription, not a decision.** Everything it takes came from
a reply somebody received: who wrote it, when, where it can be read again, which
paths it covers, and what CROS undertook in return. The command refuses a grant
with no evidence and a rate above the ceiling in
``cros.campaign.discovery.consent``, because the failure mode of a permission
system is a permission nobody can produce afterwards.

**``--check`` is the one to run second.** It reads the listing pages and prints
which links a sweep would follow, without fetching a single campaign page or
writing a row - so a pattern that matches the site's footer is discovered
against a real page and not against a bill.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import date
from urllib.parse import urlsplit

from sqlalchemy import select

from cros.campaign.discovery import ListingIngestSource, PageReader, may_fetch
from cros.campaign.discovery.retitle import TITLE_AS_GIVEN, pending_retitlings
from cros.campaign.discovery.web_text import listing_links
from cros.core.clock import SystemClock
from cros.core.errors import CrosError
from cros.infrastructure.media.http_fetcher import HttpMediaFetcher
from cros.infrastructure.media.page_reader import HttpPageReader
from cros.infrastructure.postgres.consent import consent_store
from cros.infrastructure.postgres.models import Campaign
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.workers.tasks import ingest_campaign


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.show:
            return _show()
        if args.grant:
            return _grant(args)
        if args.revoke:
            return _revoke(args)
        if args.plan:
            return _plan(args)
        if args.unplan:
            return _unplan(args.unplan)
        if args.check:
            return _check()
        if args.retitle:
            return _retitle(write=args.write)
        return _sweep()
    except CrosError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.discover",
        description="Read campaign listings under a platform's written consent.",
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--show", action="store_true", help="grants and plans on file")
    action.add_argument("--grant", metavar="DOMAIN", help="record written consent for a host")
    action.add_argument("--revoke", metavar="DOMAIN", help="withdraw consent for a host")
    action.add_argument("--plan", metavar="DOMAIN", help="add a listing to sweep on that host")
    action.add_argument("--unplan", metavar="URL", help="stop sweeping one listing")
    action.add_argument(
        "--check", action="store_true", help="show what a sweep would follow, ingesting nothing"
    )
    action.add_argument("--sweep", action="store_true", help="read the listings and ingest")
    action.add_argument(
        "--retitle",
        action="store_true",
        help="trim the site's own name off titles already on file; shows unless --write",
    )

    grant = parser.add_argument_group("recording a grant (--grant)")
    grant.add_argument("--by", help="who granted it: a name, a role, an address")
    grant.add_argument("--on", help="the date on the reply, YYYY-MM-DD")
    grant.add_argument("--evidence", help="where the written consent can be read again")
    grant.add_argument(
        "--scope",
        action="append",
        metavar="PREFIX",
        help="a path prefix the consent covers; repeatable. A whole-site grant is --scope /",
    )
    grant.add_argument("--rate", type=int, help="requests per minute CROS undertook not to exceed")
    grant.add_argument("--user-agent", help="how the platform will identify this client")
    grant.add_argument("--expires", help="the date consent runs to, YYYY-MM-DD; omit if open")
    grant.add_argument(
        "--overrides-robots",
        action="store_true",
        help="the written consent supersedes the site's robots.txt (say so only if it does)",
    )
    grant.add_argument("--reason", help="why consent was withdrawn (--revoke)")

    plan = parser.add_argument_group("recording a plan (--plan)")
    plan.add_argument("--listing", help="the page that lists campaigns")
    plan.add_argument("--pattern", help="regex matched against a link's path")
    plan.add_argument("--max", type=int, default=25, help="most campaign pages per sweep")

    repair = parser.add_argument_group("repairing titles (--retitle)")
    repair.add_argument(
        "--write",
        action="store_true",
        help="apply the trims instead of only printing them",
    )
    return parser


# =============================================================================
# What is on file
# =============================================================================


def _show() -> int:
    now = SystemClock().now()
    with session_scope() as session:
        grants = consent_store.grants(session)
        plans = consent_store.plan_rows(session)

    if not grants:
        print("No written consent is on file, so nothing is read automatically.")
        print()
        print("That is the state CROS ships in and it is not a fault: the platforms")
        print("that list clipping campaigns prohibit automated reading without their")
        print("written consent, and asking for it is a conversation, not a setting.")
        print("When a reply arrives, record it with --grant.")
    for grant in grants:
        status = "live"
        if grant.revoked_at is not None:
            status = f"revoked {grant.revoked_at.date()}"
        elif grant.expires_on is not None and now.date() > grant.expires_on:
            status = f"expired {grant.expires_on}"
        print(f"{grant.domain}  [{status}]")
        print(f"    granted by {grant.granted_by} on {grant.granted_on}")
        print(f"    evidence:  {grant.evidence}")
        print(f"    scope:     {' '.join(grant.scope_prefixes)}")
        print(f"    rate:      {grant.requests_per_minute}/min as {grant.user_agent}")
        if grant.overrides_robots:
            print("    robots.txt: superseded by the written consent")
        if grant.revoked_reason:
            print(f"    withdrawn: {grant.revoked_reason}")
        print()

    if not plans:
        print("No listings are configured. Add one with --plan.")
        return 0
    print(f"{len(plans)} listing(s):")
    for row in plans:
        mark = " " if row.active else "-"
        print(f"  {mark} {row.listing_url}")
        print(f"      links matching {row.campaign_path_pattern}, at most {row.max_campaigns}")
    return 0


# =============================================================================
# Recording
# =============================================================================


def _grant(args: argparse.Namespace) -> int:
    missing = [
        name
        for name, value in (
            ("--by", args.by),
            ("--on", args.on),
            ("--evidence", args.evidence),
            ("--scope", args.scope),
            ("--rate", args.rate),
            ("--user-agent", args.user_agent),
        )
        if not value
    ]
    if missing:
        raise CrosError(
            "a grant records what was agreed, so every part of it is required",
            missing=", ".join(missing),
            remediation=(
                "read the reply and transcribe it; if any of these is not in the reply, "
                "the reply is not yet a grant and the honest answer is to ask again"
            ),
        )

    with session_scope() as session:
        row = consent_store.record_grant(
            session,
            domain=args.grant,
            granted_by=args.by,
            granted_on=_date(args.on, "--on"),
            evidence=args.evidence,
            scope_prefixes=tuple(args.scope),
            requests_per_minute=args.rate,
            user_agent=args.user_agent,
            expires_on=_date(args.expires, "--expires") if args.expires else None,
            overrides_robots=args.overrides_robots,
        )
        domain = row.domain

    print(f"Recorded consent for {domain}.")
    print("Nothing is fetched yet: add a listing with --plan, then run --check.")
    return 0


def _revoke(args: argparse.Namespace) -> int:
    if not args.reason:
        raise CrosError(
            "a revocation must say why",
            remediation="--reason 'they asked us to stop' - it is what tells this apart later",
        )
    with session_scope() as session:
        consent_store.revoke_grant(
            session, domain=args.revoke, at=SystemClock().now(), reason=args.reason
        )
    print(f"Consent for {args.revoke} is withdrawn. Nothing on that host will be read.")
    return 0


def _plan(args: argparse.Namespace) -> int:
    if not (args.listing and args.pattern):
        raise CrosError(
            "a plan needs the listing page and which of its links are campaigns",
            remediation="--listing https://example.com/campaigns --pattern '^/c/'",
        )
    with session_scope() as session:
        consent_store.record_plan(
            session,
            domain=args.plan,
            listing_url=args.listing,
            campaign_path_pattern=args.pattern,
            max_campaigns=args.max,
        )
    print(f"Recorded {args.listing}.")
    print("Run --check before --sweep: a pattern that matches the footer is cheap to find now.")
    return 0


def _unplan(listing_url: str) -> int:
    with session_scope() as session:
        consent_store.deactivate_plan(session, listing_url=listing_url)
    print(f"{listing_url} will not be swept. The record stays, so campaigns keep their origin.")
    return 0


# =============================================================================
# Reading
# =============================================================================


def _source() -> ListingIngestSource:
    with session_scope() as session:
        grants = consent_store.grants(session)
        plans = consent_store.plans(session)
    return ListingIngestSource(
        grants=grants,
        plans=plans,
        reader=PageReader(HttpPageReader(HttpMediaFetcher())),
    )


def _check() -> int:
    """Read the listings only, and print which links a sweep would follow.

    The listing page itself is fetched - there is no way to know what a pattern
    matches without the page - and nothing beyond it is. One request per
    listing, under the same consent and the same rate as a sweep.
    """
    now = SystemClock().now()
    with session_scope() as session:
        grants = {grant.domain: grant for grant in consent_store.grants(session)}
        plans = consent_store.plans(session)

    if not plans:
        print("No listings are configured. Add one with --plan.")
        return 0

    reader = HttpPageReader(HttpMediaFetcher())
    for plan in plans:
        decision = may_fetch(plan.listing_url, grants=grants, now=now)
        print(plan.listing_url)
        if not decision.allowed:
            print(f"    {decision.verdict.value}: {decision.reason}")
            print()
            continue
        grant = decision.grant
        if grant is None:  # pragma: no cover - ALLOWED always carries one
            continue
        page = reader(plan.listing_url, grant.user_agent)
        if page is None:
            print("    the listing page is not there (404)")
            print()
            continue
        matcher = plan.matcher
        links = listing_links(page, base_url=plan.listing_url)
        matched = [link for link in links if matcher.search(_path(link))]
        print(
            f"    {len(links)} link(s) on the page, {len(matched)} matching {plan.matcher.pattern}"
        )
        for link in matched[: plan.max_campaigns]:
            print(f"      {link}")
        if len(matched) > plan.max_campaigns:
            print(f"      ... and {len(matched) - plan.max_campaigns} more, above the ceiling")
        print()
    return 0


def _sweep() -> int:
    source = _source()
    if not source.supports_polling():
        raise CrosError(
            "no live written consent covers any configured listing",
            remediation="python -m cros.cli.discover --show",
        )

    campaigns = source.fetch()
    if not campaigns:
        print("Nothing was read. --check says which links a sweep would follow, and why not.")
        return 0

    ingested = 0
    for campaign in campaigns:
        result = ingest_campaign(
            source=campaign.source,
            external_id=campaign.external_id,
            title=campaign.title,
            raw_brief=campaign.raw_brief,
            url=campaign.url,
            advertiser=campaign.advertiser,
            extra=dict(campaign.metadata),
        )
        marker = "+" if result["created"] else " "
        print(f"{marker} {campaign.title}")
        print(f"    {campaign.url}")
        ingested += 1 if result["created"] else 0

    print()
    print(f"{len(campaigns)} page(s) read, {ingested} new campaign(s).")
    print("Each one is at DISCOVERED: the gates, the scoring and you all still happen.")
    return 0


# =============================================================================
# Repairing what is already on file
# =============================================================================


def _retitle(*, write: bool) -> int:
    """Trim the site's own name off the titles already stored.

    Shows by default and writes only when asked, the same way ``--check`` stands
    in front of ``--sweep``: this rewrites the line the operator identifies a
    campaign by, on every row at once, and a regex that trims one segment too
    many should be read on a screen before it is kept.

    The title the page gave is put on ``Campaign.extra`` under
    ``title_as_given`` when it is overwritten, so the trim can be undone without
    fetching the page again.
    """
    with session_scope() as session:
        rows = session.execute(select(Campaign.id, Campaign.title, Campaign.url)).all()
        repairs = pending_retitlings((row.id, row.title, row.url) for row in rows)
        if not repairs:
            print(f"{len(rows)} campaign(s) on file, none carrying a site name in the title.")
            return 0

        for repair in repairs:
            print(f"  {repair.was}")
            print(f"-> {repair.now}")
        print()

        if not write:
            print(f"{len(repairs)} title(s) would be trimmed. Nothing was written: add --write.")
            return 0

        by_id = {repair.campaign_id: repair for repair in repairs}
        for campaign in session.execute(select(Campaign).where(Campaign.id.in_(by_id))).scalars():
            repair = by_id[campaign.id]
            extra = dict(campaign.extra)
            extra.setdefault(TITLE_AS_GIVEN, repair.was)
            campaign.title = repair.now
            campaign.extra = extra

    print(f"{len(repairs)} title(s) trimmed. The page's own title is on extra.title_as_given.")
    return 0


def _date(raw: str, flag: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise CrosError(f"{flag} must be a date as YYYY-MM-DD", got=raw) from exc


def _path(url: str) -> str:
    return urlsplit(url).path or "/"


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
