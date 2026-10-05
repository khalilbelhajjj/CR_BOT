"""Measure the deterministic parser on briefs it was not built from.

    python scripts/measure_rule_parser.py                    # every source, held out in turn
    python scripts/measure_rule_parser.py --holdout listing:clipping.net
    python scripts/measure_rule_parser.py --show-disagreements 12

**The question this answers is not "is it accurate".** It cannot be, because
there is no ground truth on this machine: the reference specs in
``campaign_rules`` were written by a model - 293 of them by ``llama3.1``, which
the 2026-10-04 measurement caught answering ``USD`` for a brief that says
*Payment usdt*, and 58 by ``claude-opus-5``. Calling a disagreement with that an
error would be grading a parser against a known-fallible marker and reporting the
marker's mistakes as the parser's.

So three numbers are reported instead, and they answer different things:

**Coverage** - on what fraction of briefs does the parser fill this field at all?
This needs no reference, and it is the number that says whether the patterns fire
on a source they were not written against. A grammar tuned to contentnrewards
that reads nothing on clipping.net shows up here and nowhere else.

**Agreement** - where both the parser and the reference filled a field, how often
do they match? Reported **split by reference model**, because agreeing with
``llama3.1`` and agreeing with ``claude-opus-5`` are not the same evidence.

**Disagreements** - printed, with the brief text, for a person to read. On a
noisy reference this is the only thing that settles who was right, and it is
cheap: the briefs are 669 characters on average.

**Held out by source, not at random.** A random split leaks: 100 of the 191
briefs are contentrewards and they share a layout, so a random 80/20 puts near
neighbours of every test brief in the training half and measures memorisation.
Splitting by source asks the question that matters for a campaign discovered
tomorrow - does this work on a page shape nobody tuned against?
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from cros.campaign.parsing.rule_parser import RuleBriefParser
from cros.core.ports.campaign_source import RawCampaign
from cros.infrastructure.postgres.models import Campaign, CampaignRules
from cros.infrastructure.postgres.session import session_scope

#: The fields this parser claims to read. Nothing else is scored, because
#: scoring a field the parser deliberately leaves to a model would report a
#: design decision as a failure.
FIELDS = (
    "payout.rate",
    "payout.rate_basis_views",
    "payout.currency",
    "payout.minimum_views",
    "payout.per_creator_cap",
    "publication.allowed_platforms",
    "payout.platform_rates",
)


@dataclass
class FieldTally:
    filled: int = 0
    reference_filled: int = 0
    both: int = 0
    agreed: int = 0
    disagreements: list[tuple[str, Any, Any]] = field(default_factory=list)


@dataclass
class Tally:
    briefs: int = 0
    quantified: int = 0
    reference_quantified: int = 0
    parked: int = 0
    unparsed_total: int = 0
    fields: dict[str, FieldTally] = field(default_factory=lambda: defaultdict(FieldTally))


def _dig(spec: dict[str, Any], path: str) -> Any:
    node: Any = spec
    for part in path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(part)
    return node


def _empty(value: Any) -> bool:
    return value is None or value == [] or value == () or value == ""


def _comparable(path: str, value: Any) -> Any:
    """Put both sides in one shape before comparing.

    Numbers arrive as ``Decimal`` from the parser and as ``str`` or ``float``
    from stored JSON, and ``Decimal("1.00") != "1.0"`` is a disagreement about
    serialisation rather than about the brief. Platform lists are compared as
    sets: the order a brief happens to print them in is not a fact about the
    campaign.
    """
    if _empty(value):
        return None
    if path == "publication.allowed_platforms":
        # **Canonicalised on both sides, and this was a measurement bug.**
        # ``PublicationRules.allowed_platforms`` is the one platform field the
        # schema does *not* canonicalise - only ``PlatformRate.platform`` has a
        # validator - so a model-written reference stores ``YouTube Shorts`` and
        # ``Instagram Reels`` where this parser stores ``youtube`` and
        # ``instagram``. Comparing the raw strings reported agreement of 1/4 for
        # what is the same answer in two spellings, and eligibility compares
        # through ``platforms.permits_platform``, which folds them too.
        from cros.core.domain.platforms import canonical_platform

        return frozenset(canonical_platform(str(v)) for v in value)
    if path == "payout.platform_rates":
        from cros.core.domain.platforms import canonical_platform

        out = set()
        for entry in value:
            if isinstance(entry, dict):
                rate = entry.get("rate")
                out.add((canonical_platform(str(entry.get("platform", ""))), _num(rate)))
        return frozenset(out)
    if path.endswith(("rate", "cap", "views")):
        return _num(value)
    return str(value).strip().upper()


def _num(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        # Quantised so that 1 and 1.00 are the same number, which they are.
        return Decimal(str(value)).normalize()
    except Exception:
        return None


def _spec_of(parsed: Any) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(parsed.model_dump_json())
    return loaded


def measure(holdout: str | None, show: int) -> int:
    parser = RuleBriefParser()
    by_source: dict[str, Tally] = defaultdict(Tally)
    by_reference_model: dict[str, Tally] = defaultdict(Tally)

    with session_scope() as session:
        rows = session.execute(
            select(Campaign, CampaignRules)
            .outerjoin(
                CampaignRules,
                (CampaignRules.campaign_id == Campaign.id) & CampaignRules.is_current.is_(True),
            )
            .where(Campaign.raw_brief.isnot(None))
        ).all()

        for campaign, reference in rows:
            raw = RawCampaign(
                source=campaign.source,
                external_id=campaign.external_id,
                url=campaign.url,
                title=campaign.title,
                raw_brief=campaign.raw_brief,
                discovered_at=campaign.discovered_at,
                advertiser=campaign.advertiser,
            )
            call = parser.parse(raw)
            mine = _spec_of(call.result.rules)
            theirs = reference.rules_spec if reference is not None else None
            model = (reference.model_id if reference is not None else None) or "(no reference)"

            for bucket in (by_source[campaign.source], by_reference_model[model]):
                bucket.briefs += 1
                bucket.quantified += int(bool(_dig(mine, "payout.rate")))
                bucket.parked += int(bool(mine.get("unparsed_clauses")))
                bucket.unparsed_total += len(mine.get("unparsed_clauses") or [])
                if theirs:
                    bucket.reference_quantified += int(bool(_dig(theirs, "payout.rate")))

                for path in FIELDS:
                    tally = bucket.fields[path]
                    ours = _comparable(path, _dig(mine, path))
                    ref = _comparable(path, _dig(theirs, path)) if theirs else None
                    tally.filled += int(ours is not None)
                    tally.reference_filled += int(ref is not None)
                    if ours is not None and ref is not None:
                        tally.both += 1
                        if ours == ref:
                            tally.agreed += 1
                        elif len(tally.disagreements) < 64:
                            tally.disagreements.append((str(campaign.id), ours, ref))

    _report("BY SOURCE", by_source, holdout=holdout)
    _report("BY REFERENCE MODEL", by_reference_model, holdout=None)

    if show:
        print("\n--- disagreements to read ---")
        shown = 0
        for source, bucket in by_source.items():
            for path, ft in bucket.fields.items():
                for campaign_id, ours, ref in ft.disagreements:
                    if shown >= show:
                        return 0
                    print(
                        f"  {source} {campaign_id[:8]} {path}\n    ours={ours!r}\n    ref ={ref!r}"
                    )
                    shown += 1
    return 0


def _report(heading: str, buckets: dict[str, Tally], *, holdout: str | None) -> None:
    print(f"\n=== {heading} ===")
    for name, tally in sorted(buckets.items(), key=lambda kv: -kv[1].briefs):
        mark = "  [HELD OUT]" if holdout and name == holdout else ""
        print(f"\n{name}  n={tally.briefs}{mark}")
        print(
            f"  quantified: parser {tally.quantified}/{tally.briefs}"
            f"   reference {tally.reference_quantified}/{tally.briefs}"
        )
        print(
            f"  parked for review: {tally.parked}/{tally.briefs}"
            f"   ({tally.unparsed_total} unread quantities in total)"
        )
        print(f"  {'field':34} {'coverage':>10} {'both':>6} {'agree':>7}")
        for path in FIELDS:
            ft = tally.fields[path]
            coverage = f"{ft.filled}/{tally.briefs}"
            agree = f"{ft.agreed}/{ft.both}" if ft.both else "-"
            print(f"  {path:34} {coverage:>10} {ft.both:>6} {agree:>7}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--holdout",
        default=None,
        help="label one source as held out in the report (does not change the parser - "
        "the parser has no fitted parameters, which is the point)",
    )
    ap.add_argument("--show-disagreements", type=int, default=0, dest="show")
    args = ap.parse_args(argv)
    return measure(args.holdout, args.show)


if __name__ == "__main__":
    sys.exit(main())
