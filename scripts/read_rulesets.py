"""Fetch the documents campaigns named, and stop at the text.

    python scripts/read_rulesets.py                # the first 5, and write them
    python scripts/read_rulesets.py --limit 25
    python scripts/read_rulesets.py --all          # every mandated document
    python scripts/read_rulesets.py --host docs.google.com

**This one makes real requests.** Unlike ``ruleset_mandates.py`` beside it, which
holds no HTTP client at all, this script fetches - so it is bounded by default:
five documents unless somebody asks for more. 194 requests to hosts that granted
nothing is not a thing to do by typing a command with no arguments.

Every request is checked against the per-URL mandate first, so the only URLs that
can be requested are ones a ``campaign_external_rulesets`` row names exactly. See
``external_rules/mandate.py`` for why the row is the authority and not a grant,
and ``external_rules/reader.py`` for why ``robots.txt`` is not consulted and how
that choice is recorded.

**It cannot approve anything.** A successful read writes ``FETCHED``, which is
outside ``COVERING_STATES``, so RULE COVERAGE does not move and no campaign
becomes approvable. Turning the text into constraints is a model call and a
separate pass; this one answers the cheap question that reshapes it - how many of
these documents are readable at all without an account.
"""

from __future__ import annotations

import argparse
import collections
import sys
from datetime import UTC, datetime

from sqlalchemy import select

from cros.campaign.external_rules.mandate import mandates_from
from cros.campaign.external_rules.reader import (
    DEFAULT_REQUESTS_PER_MINUTE,
    MandatedReader,
    ReadOutcome,
)
from cros.core.scoring.models import RulesetState
from cros.infrastructure.postgres.external_rulesets import external_ruleset_store
from cros.infrastructure.postgres.models import CampaignExternalRuleset
from cros.infrastructure.postgres.session import session_scope

#: Small on purpose. A first run should cost five requests and tell you whether
#: the whole idea works, which is what it did: see the note for 2026-10-04.
DEFAULT_LIMIT = 5


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="how many to read")
    parser.add_argument("--all", action="store_true", help="read every mandated document")
    parser.add_argument("--host", type=str, default=None, help="only documents on this host")
    parser.add_argument(
        "--rate", type=int, default=None, help="requests per minute per host (default 4)"
    )
    args = parser.parse_args(argv)

    from cros.infrastructure.media.http_fetcher import HttpMediaFetcher
    from cros.infrastructure.media.page_reader import HttpPageReader

    now = datetime.now(UTC)
    reader = MandatedReader(
        fetch=HttpPageReader(HttpMediaFetcher()),
        requests_per_minute=args.rate or DEFAULT_REQUESTS_PER_MINUTE,
    )

    outcomes: collections.Counter[str] = collections.Counter()
    by_host: collections.Counter[str] = collections.Counter()
    lines: list[str] = []

    # **One transaction per document, not one for the pass.** The first full run
    # held a single transaction open across 170 paced requests - forty-five
    # minutes - so a machine sleep would have discarded every document it had
    # already paid a request for, and nothing was visible in the table while it
    # ran. This machine slept four times on 2026-10-04. A pass that cannot
    # survive that is a pass that will be run twice.
    with session_scope() as session:
        every = list(session.execute(select(CampaignExternalRuleset)).scalars().all())
        mandates = mandates_from(
            [(str(r.campaign_id), external_ruleset_store.ruleset_of(r)) for r in every]
        )

        query = (
            select(CampaignExternalRuleset)
            .where(
                CampaignExternalRuleset.mandatory.is_(True),
                CampaignExternalRuleset.url.isnot(None),
                # A retry is the point of ``UNREACHABLE``: a 403 yesterday, or a
                # shell fetched before this host had a representation rule, is not
                # an instruction to stop. ``UNSUPPORTED`` is excluded because
                # nothing an HTTP request can do will help it, and ``PARSED`` and
                # ``FETCHED`` already have their text.
                CampaignExternalRuleset.state.in_(
                    (RulesetState.REFERENCED.value, RulesetState.UNREACHABLE.value)
                ),
            )
            .order_by(CampaignExternalRuleset.state_changed_at.asc())
        )
        if args.host:
            query = query.where(CampaignExternalRuleset.host == args.host)
        queue = [
            (row.campaign_id, row.source_id, row.url, row.host)
            for row in session.execute(query).scalars().all()
        ]
        if not args.all:
            queue = queue[: max(1, args.limit)]

    print(f"\n{len(queue)} document(s) to read.\n", flush=True)

    for campaign_id, source_id, url, host in queue:
        assert url is not None  # the query says so
        result = reader.read(url, mandates=mandates)
        outcomes[result.outcome.value] += 1
        by_host[f"{host or '-'} {result.outcome.value}"] += 1
        line = f"  {result.outcome.value:14} {(host or '-'):22} {result.detail[:66]}"
        lines.append(line)
        # Printed as it happens as well as summarised at the end: a paced pass is
        # minutes long and a reader watching it needs to see it moving.
        print(line, flush=True)

        with session_scope() as session:
            if result.stored and result.text is not None:
                external_ruleset_store.record_fetch(
                    session,
                    campaign_id=campaign_id,
                    source_id=source_id,
                    text=result.text,
                    now=now,
                )
            elif result.outcome is ReadOutcome.NEEDS_A_PERSON:
                # UNSUPPORTED, which is what that state already means: there is
                # nothing an HTTP request can get. A Drive folder joins the five
                # Discords rather than looking like a fetch that keeps failing.
                external_ruleset_store.record_state(
                    session,
                    campaign_id=campaign_id,
                    source_id=source_id,
                    state=RulesetState.UNSUPPORTED,
                    now=now,
                    error=result.detail,
                )
            elif result.outcome in (
                ReadOutcome.ABSENT,
                ReadOutcome.FAILED,
                ReadOutcome.TOO_THIN,
                ReadOutcome.NEEDS_AN_ACCOUNT,
            ):
                # UNREACHABLE rather than left at REFERENCED: the attempt is a
                # fact and the next pass should not spend a request re-learning
                # it. ``last_error`` carries why, and the row stays blocking
                # because an unread document is an unread document whatever the
                # reason.
                external_ruleset_store.record_state(
                    session,
                    campaign_id=campaign_id,
                    source_id=source_id,
                    state=RulesetState.UNREACHABLE,
                    now=now,
                    error=result.detail,
                )

    print("\nOutcomes")
    for outcome, count in outcomes.most_common():
        print(f"  {count:4}  {outcome}")
    print("\nBy host")
    for key, count in sorted(by_host.items()):
        print(f"  {count:4}  {key}")
    print(
        "\nFETCHED means the text is on the row. It does **not** mean the rules are "
        "known:\nFETCHED is outside COVERING_STATES, so RULE COVERAGE has not moved "
        "and nothing\nbecame approvable. Parsing the text is a separate pass."
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - a script
    sys.exit(main())
