"""Which external rulesets a campaign says govern it, from what is on file.

**Nothing is fetched here.** The detector reads the brief text and the material
links already stored and answers one question: *does this campaign invoke rules
we have not read?* That answer is worth having before any fetcher exists,
because it is what makes ``EXTERNAL_RULES_UNREAD`` raisable today - and the
blocker is the thing that stops a campaign with excellent economics being
approved on rules nobody has seen.

**Calibrated on the live base, 2026-10-03**, and the calibration is the whole
design:

====================  ====  ====================================  ============
source                   n  "Reference materials" in the text     "discord"
====================  ====  ====================================  ============
site:contentrewards     94                                    94            5
listing:clipping.net    85                                     0           79
drive                    4                                     0            1
manual                   2                                     0            0
====================  ====  ====================================  ============

So the word *discord* appears in 79 clipping.net briefs and **none of them is a
rule source** - it is the site's footer, ``LinkedIn X (Twitter) Discord
Instagram``, and that source states no reference materials at all. Meanwhile
the five Discords inside a contentrewards *Reference materials* block are real.

That is why the only evidence this module accepts is a **named block**. A bare
word anywhere on a page is never a ruleset. The operator said it plainly: *ne
compte pas les 79 Discord de clipping.net comme 79 corpus manquants.*

**Conservative in one direction only.** A false positive costs an extra REVIEW,
which is cheap and recoverable. A false negative is the situation that exists
today - a campaign approved on rules nobody read. So this module only ever
*adds* rulesets. It has no path that concludes "the corpus is empty, remove a
blocker"; the single negative phrase it understands
(``No reference materials provided``, on 2 briefs) merely declines to add one.

The honest version of this reads HTML anchors through
``web_text.material_links``, which the re-fetch dry run says would capture 59
links. That work is deliberately not a prerequisite: the detector's job is to
say "I do not know", and it can do that from the text it already has.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from typing import Any, Final
from urllib.parse import urlsplit

from cros.core.scoring.models import ExternalRuleset, RulesetKind, RulesetState

#: The heading that opens a reference-materials block. Found on 94 of 94
#: contentrewards briefs and 0 of 85 clipping.net briefs, which is as clean a
#: separation as a text marker gets.
_BLOCK_HEADING: Final[re.Pattern[str]] = re.compile(r"Reference materials", re.IGNORECASE)

#: Where the block ends. Measured against all 94: every one of them terminates
#: on one of these, median span 23 characters, longest 514. An unterminated
#: block would otherwise swallow the leaderboard and the view chart.
_BLOCK_END: Final[re.Pattern[str]] = re.compile(
    r"(Content requirements|Top clippers|Rank 1|Views Views|Accepting clips|Status |"
    r"Campaign details|Payout|Minimum video length)",
    re.IGNORECASE,
)

#: The site's own way of saying there is nothing to read. Two briefs on the live
#: base. It stops a ruleset being invented; it never removes one.
_NOTHING_PROVIDED: Final[re.Pattern[str]] = re.compile(
    r"No reference materials? provided", re.IGNORECASE
)

#: How far past the heading to look for the terminator. Generous against the
#: measured maximum of 514 and bounded so a brief with no terminator at all
#: cannot turn the block into the rest of the document.
_MAX_BLOCK: Final[int] = 900

#: The document labels that actually appear inside those blocks, with the kind
#: each one implies. Counted on the live base: Google Docs 74, Google Drive 45,
#: Dropbox 6, Notion 8, Discord 5, Linkin.bio 1, frame.io 1.
#:
#: ``Google Drive`` is a ``FOLDER`` and ``Google Docs`` a ``DOC`` because the
#: distinction decides what a future reader has to do - enumerate, or read.
_LABEL_KINDS: Final[tuple[tuple[str, RulesetKind], ...]] = (
    ("Google Docs", RulesetKind.DOC),
    ("Google Drive", RulesetKind.FOLDER),
    ("Dropbox", RulesetKind.DOC),
    ("app.notion.com", RulesetKind.DOC),
    ("Notion", RulesetKind.DOC),
    ("Discord", RulesetKind.CHAT),
    ("WeTransfer", RulesetKind.DOC),
    ("OneDrive", RulesetKind.FOLDER),
    ("frame.io", RulesetKind.DOC),
    ("Linkin.bio", RulesetKind.UNKNOWN),
)

#: Host -> kind, for a link we actually hold. Matched on the registrable tail
#: the way ``web_text._MATERIAL_HOSTS`` is, so ``drive.google.com.evil.test``
#: does not pass as Drive.
_HOST_KINDS: Final[tuple[tuple[str, RulesetKind], ...]] = (
    ("docs.google.com", RulesetKind.DOC),
    ("drive.google.com", RulesetKind.FOLDER),
    ("dropbox.com", RulesetKind.DOC),
    ("notion.so", RulesetKind.DOC),
    ("notion.site", RulesetKind.DOC),
    ("notion.com", RulesetKind.DOC),
    ("wetransfer.com", RulesetKind.DOC),
    ("we.tl", RulesetKind.DOC),
    ("mega.nz", RulesetKind.DOC),
    ("onedrive.live.com", RulesetKind.FOLDER),
    ("1drv.ms", RulesetKind.FOLDER),
    ("frame.io", RulesetKind.DOC),
    ("discord.gg", RulesetKind.CHAT),
    ("discord.com", RulesetKind.CHAT),
)


def _kind_of_host(host: str) -> RulesetKind:
    lowered = host.lower()
    for tail, kind in _HOST_KINDS:
        if lowered == tail or lowered.endswith("." + tail):
            return kind
    return RulesetKind.UNKNOWN


def _source_id(campaign_id: str, discriminator: str) -> str:
    """A stable id for a ruleset nothing has persisted.

    Derived from the campaign and the thing itself, so two dry runs over an
    unchanged database produce the same ids and their cards can be diffed.
    """
    digest = hashlib.sha256(f"{campaign_id}|{discriminator}".encode()).hexdigest()
    return f"rs_{digest[:12]}"


def _block_of(brief: str) -> str | None:
    """The reference-materials block's contents, or ``None`` if there is none."""
    opening = _BLOCK_HEADING.search(brief)
    if opening is None:
        return None
    window = brief[opening.end() : opening.end() + _MAX_BLOCK]
    closing = _BLOCK_END.search(window)
    return window[: closing.start()] if closing else window


def detect(
    *,
    campaign_id: str,
    brief: str,
    materials: Sequence[Sequence[str]] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> tuple[ExternalRuleset, ...]:
    """Every external ruleset this campaign invokes, as far as the file shows.

    ``materials`` are the ``[label, url]`` pairs ``material_links`` wrote into
    ``extra``; they are the strongest evidence and come first. The text block is
    the fallback for the 79 campaigns that reference a corpus whose link was
    never captured.

    A campaign is credited at most one ruleset per distinct label, which is a
    deliberate under-count: a block reading ``Google Docs Google Docs Google
    Docs Google Docs`` is four documents, and reporting four unread documents
    rather than one changes no decision while making the card four times
    longer. The blocker is the same either way.
    """
    if materials is None and extra is not None:
        raw = extra.get("materials")
        materials = raw if isinstance(raw, list) else None

    out: list[ExternalRuleset] = []
    seen: set[str] = set()

    for pair in materials or ():
        if len(pair) < 2:
            continue
        label, url = str(pair[0]), str(pair[1])
        host = urlsplit(url).netloc.lower()
        kind = _kind_of_host(host)
        key = f"link:{url}"
        if key in seen:
            continue
        seen.add(key)
        out.append(
            ExternalRuleset(
                source_id=_source_id(campaign_id, key),
                label=label or host or url,
                kind=kind,
                # A link we hold and have not opened. ``UNSUPPORTED`` for a
                # chat, because there is no document behind an invitation and
                # calling it REFERENCED would imply a fetcher could help.
                state=(
                    RulesetState.UNSUPPORTED
                    if kind is RulesetKind.CHAT
                    else RulesetState.REFERENCED
                ),
                mandatory=True,
                detected_by="materials_link",
                url=url,
                host=host or None,
            )
        )

    block = _block_of(brief)
    if block is None:
        return tuple(out)
    if _NOTHING_PROVIDED.search(block):
        # The site says there is nothing. That declines to add a ruleset; it
        # does not remove the ones the links above produced, and it is the only
        # negative this module understands.
        return tuple(out)

    matched = False
    for label, kind in _LABEL_KINDS:
        if label.lower() not in block.lower():
            continue
        matched = True
        key = f"label:{label.lower()}"
        if key in seen:
            continue
        seen.add(key)
        out.append(
            ExternalRuleset(
                source_id=_source_id(campaign_id, key),
                label=label,
                kind=kind,
                state=(
                    RulesetState.UNSUPPORTED
                    if kind is RulesetKind.CHAT
                    else RulesetState.REFERENCED
                ),
                mandatory=True,
                detected_by="reference_materials_block",
            )
        )

    if not matched and not out:
        # **A named block holding something we do not recognise is still a
        # corpus we have not read**, and the first dry run is what found this:
        # 7 campaigns reference `reachclipping.com`, `trendstory.io`,
        # `content.clipalphafutures.com`, `clipback.fun`, `MP4 file`,
        # `JPG file`. Those are brand content sites and raw footage - exactly
        # the reference material the block is for - and the label table has no
        # entry for any of them.
        #
        # Falling through silently would have been the one failure mode this
        # module may not have: concluding "no corpus" from "no recognised
        # label". So the block's own words become the label, the kind is
        # UNKNOWN, and the blocker is raised. A label table that grows later
        # only makes the card more specific; it never changes the decision.
        summary = " ".join(block.split())[:80]
        if summary:
            key = f"block:{summary.lower()}"
            out.append(
                ExternalRuleset(
                    source_id=_source_id(campaign_id, key),
                    label=summary,
                    kind=RulesetKind.UNKNOWN,
                    state=RulesetState.REFERENCED,
                    mandatory=True,
                    detected_by="reference_materials_block_unrecognised",
                )
            )
    return tuple(out)
