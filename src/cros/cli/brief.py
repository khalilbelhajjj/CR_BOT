"""Hand CROS a brief you already have the text of.

    python -m cros.cli.brief --file brief.txt
    python -m cros.cli.brief --file brief.txt --title "SEGA - Crazy Taxi"
    python -m cros.cli.brief --file -                # read it from stdin
    python -m cros.cli.brief --file brief.txt --url https://whop.com/...

**The third shape a brief arrives in, and the one with no ingress.** A brief
reaches CROS as a file in a Drive folder (``cli.drive --poll``), as a Drive
document link (``cli.drive --brief``), or as *text on a page the operator is
reading* - a campaign whose rules live in the Whop listing itself, in a Discord
message, in a PDF they were sent. That third case has always been the nominal
path (see ``campaign/discovery/manual.py``: the operator supplies the campaign
because no platform publishes a listing API) and until now the only way to walk
it was to paste into Telegram. That is the right interface from a phone and the
wrong one from the keyboard the operator is already typing at.

Nothing else differs. The brief is claimed on the hash of its own text, so
submitting the same one twice finds the campaign that is already there; and
everything after ingestion - parsing, the gates, eligibility, scoring - does
not care where the words came from.

**The title is the operator's, not the model's.** It is what every card, list
and log line will show long before anything is parsed, so it is asked for
rather than guessed at; unset, the first non-empty line is used, which is what
a brief's first line almost always is.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from cros.campaign.discovery import ManualIngestSource
from cros.core.errors import CrosError
from cros.infrastructure.workers.tasks import ingest_campaign

#: Enough to name a campaign in a list; the whole brief is stored regardless.
MAX_TITLE_CHARS = 120


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        text = _text_of(args.file)
        campaign = ManualIngestSource().submit(
            raw_brief=text,
            title=args.title or _first_line(text),
            url=args.url,
            advertiser=args.advertiser,
            metadata={"submitted_by": "operator", "via": "cli.brief"},
        )
        result = ingest_campaign(
            source=campaign.source,
            external_id=campaign.external_id,
            title=campaign.title,
            raw_brief=campaign.raw_brief,
            url=campaign.url,
            advertiser=campaign.advertiser,
            extra=dict(campaign.metadata),
        )
    except CrosError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"{campaign.title}")
    print(f"    {len(campaign.raw_brief)} chars")
    if result["created"]:
        print(f"\nIngested {result['campaign_id']}")
        print("Advance it with: python -m cros.cli.review --list")
    else:
        # A normal outcome rather than a failure: the same words are already a
        # campaign, and making a second one would split its history in two.
        print(f"\nAlready known: {result['campaign_id']} carries this exact text.")
    return 0


def _text_of(source: Path | None) -> str:
    """The brief, from a file or from stdin, refusing an empty one.

    Stdin is offered because a brief is usually already on the clipboard, and
    a temporary file whose only purpose is to be read once and deleted is a
    step that exists for the software rather than for the person.
    """
    raw = sys.stdin.read() if source is None else source.read_text(encoding="utf-8")
    if not raw.strip():
        raise CrosError(
            "That brief is empty",
            remediation="pass a file with the campaign's rules in it, or pipe them in",
        )
    return raw


def _first_line(text: str) -> str:
    """The first line that says something, trimmed to fit a card."""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped[:MAX_TITLE_CHARS]
    # Unreachable while ``_text_of`` refuses blank input, and cheap insurance
    # against a brief that is one very long unbroken line of whitespace.
    return "Untitled brief"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m cros.cli.brief",
        description="Ingest a campaign brief you already have the text of.",
    )
    parser.add_argument(
        "--file",
        type=_path_or_stdin,
        required=True,
        help="the brief's text file; '-' reads stdin",
    )
    parser.add_argument("--title", help="what to call it; defaults to the first line")
    parser.add_argument("--url", help="where the campaign is listed, for the record")
    parser.add_argument("--advertiser", help="who is paying, if the brief does not say")
    return parser


def _path_or_stdin(value: str) -> Path | None:
    return None if value == "-" else Path(value)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
