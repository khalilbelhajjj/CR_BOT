"""What a campaign is *called*, for the two surfaces that show one to a person.

The board and the phone answer the same questions - where did this come from,
what does the parser say it is - and they answer them from the same rows. They
had two copies of the first answer already: ``site_name_of`` lived in the board
store under a docstring claiming it was there "so the board and the phone cannot
disagree", while ``campaign_alerts`` kept a private twin of it. Nothing had
drifted yet except the comments, which is the moment to merge rather than the
moment to leave it.
"""

from __future__ import annotations

from cros.campaign.discovery.web_text import without_site_name
from cros.infrastructure.postgres.models import Campaign


def site_name_of(campaign: Campaign) -> str:
    """What to call the place a campaign came from, for a human.

    The ingress records a display name on the row when it has one - the site
    scraper does. Everything else falls back to the source string, which is
    ``listing:whop.com`` or ``email`` and is still the true answer to "where did
    this come from", just less pretty. Never guessed and never blank: a campaign
    whose origin the operator cannot see is one they cannot sanity-check.
    """
    extra = campaign.extra or {}
    recorded = str(extra.get("site_name") or "").strip()
    if recorded:
        return recorded
    source = campaign.source or "unknown"
    # ``site:whop`` and ``listing:whop.com`` both read better as their tail.
    return source.split(":", 1)[1] if ":" in source else source


def summary_for_a_person(summary: str, *, url: str | None) -> str:
    """A parser summary with the site's own name trimmed off the end.

    The parser reads the page text, and a clipping page's text opens with its
    ``<title>`` - boilerplate included - so on a thin page the model's summary is
    that title verbatim: *"Join CSGORoll x Clipping Campaign | CLIPPING |
    CLIPPING"*, printed under a heading that has just been trimmed of exactly
    those words, beside a card that already names the site.

    Trimmed here rather than in the parser, deliberately. The prompt's version
    is the cache key for every spec on file, so a change there re-reads
    ninety-three briefs at ten minutes each to fix a line of presentation - and
    the stored summary is the model's answer, which is a thing to keep as given
    and to *display* well.
    """
    return without_site_name(summary, url=url) if summary and url else summary
