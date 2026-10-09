"""A unit grammar over brief text: money, views, rates, and what binds them.

This is the layer that has to survive a source nobody has seen yet, so it is
written against the *syntax of quantities* rather than the vocabulary of a site.
``$1.00 per 1K views`` and ``earn $ 50 per 100k views`` share no words beyond
``per`` and ``views``; they share a shape, and the shape is what is matched here.

**Why a grammar and not an extractor.** Three facts about real briefs, each
measured on data on file 2026-10-05, make a per-field regex the wrong unit:

1. **The rate basis varies between sources.** contentrewards prints
   ``Per 1K views``; clipping.net prints ``per 100k views``. Normalising either
   one silently is a factor-of-a-hundred error in what a campaign pays, so
   :class:`Rate` carries its own ``basis_views`` and nothing here divides.

2. **One word flips a number's meaning.** ``earn up to $200 per 100k`` states a
   ceiling; ``earn $50 per 100k`` states a rate. A pattern that captures the
   money and ignores the three characters in front of it reads a cap as a rate.
   So every quantity is matched *with* its modifier, and a quantity whose
   modifier is unrecognised is not claimed at all.

3. **The text is not clean.** contentrewards wraps figures in Unicode bidi
   isolates (``U+2066``/``U+2069``) and arrives HTML-escaped - ``We&#x27;re`` -
   so ``$3,645`` can arrive wrapped in them. :func:`normalise` is not
   a convenience; without it the money pattern misses the budget on every
   contentrewards brief.

**Nothing here decides anything.** A match is evidence with a span attached. The
spans are what let :mod:`cros.campaign.parsing.rule_parser` prove that every
quantity in a brief was either used or declared unread, which is the property
that keeps a deterministic parser honest: silence has to be *earned*, not
produced by a pattern that happened not to fire.
"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Final

__all__ = [
    "Bound",
    "Match",
    "Money",
    "Rate",
    "ViewCount",
    "find_money",
    "find_payment_methods",
    "find_platforms",
    "find_rates",
    "find_view_counts",
    "normalise",
    "platform_positions",
    "unclaimed_quantity_spans",
]


# --- Normalisation ----------------------------------------------------------
#
# Bidi isolates and friends. These are invisible, so a brief carrying them looks
# identical to one that does not, and a pattern that fails on them fails
# silently - the worst failure shape this project has.
_INVISIBLE = {
    "\u2066",  # LEFT-TO-RIGHT ISOLATE
    "\u2067",  # RIGHT-TO-LEFT ISOLATE
    "\u2068",  # FIRST STRONG ISOLATE
    "\u2069",  # POP DIRECTIONAL ISOLATE
    "\u200e",  # LEFT-TO-RIGHT MARK
    "\u200f",  # RIGHT-TO-LEFT MARK
    "\u200b",  # ZERO WIDTH SPACE
    "\ufeff",  # ZERO WIDTH NO-BREAK SPACE
}


def normalise(text: str) -> str:
    """Make brief text matchable without changing what it says.

    HTML-unescaped, NFKC-folded, stripped of invisible direction marks, and
    whitespace-collapsed. NFKC matters for more than tidiness: it folds the
    full-width and non-breaking spaces these pages use between a currency sign
    and its figure, which is why a plain ``$ 200`` and a non-breaking-space
    ``$200`` can share one
    pattern.

    Entities are unescaped **before** folding, because the escape is what the
    scrape delivered - ``&#x27;`` is an apostrophe that has not been decoded
    yet, not a literal six characters the advertiser wrote.
    """
    out = html.unescape(text)
    out = unicodedata.normalize("NFKC", out)
    out = "".join(ch for ch in out if ch not in _INVISIBLE)
    return re.sub("[ \\t\\u00a0]+", " ", out)


# --- What a quantity is for -------------------------------------------------


class Bound(StrEnum):
    """Which side of a quantity a modifier pins down.

    ``EXACT`` is the only one that may become a rate. The others are limits, and
    a limit read as a rate is how a campaign paying ``$50`` gets scored as
    paying ``$200`` - measured on clipping.net text, where both phrasings occur
    within one sentence of each other.
    """

    EXACT = "EXACT"
    CAP = "CAP"
    FLOOR = "FLOOR"
    #: A modifier was present but is not one this grammar knows. Deliberately
    #: distinct from ``EXACT``: an unknown qualifier means the number is not
    #: claimable, not that it is unqualified.
    UNKNOWN = "UNKNOWN"


# The words, longest first so ``up to`` wins over ``to``. Kept as one table
# rather than three because the only thing that differs between sources is which
# of these they happen to use.
_MODIFIERS: tuple[tuple[str, Bound], ...] = (
    ("up to", Bound.CAP),
    ("as much as", Bound.CAP),
    ("at most", Bound.CAP),
    ("maximum of", Bound.CAP),
    ("max payout", Bound.CAP),
    ("maximum", Bound.CAP),
    ("max", Bound.CAP),
    ("at least", Bound.FLOOR),
    ("minimum of", Bound.FLOOR),
    ("min payout", Bound.FLOOR),
    ("minimum", Bound.FLOOR),
    ("min", Bound.FLOOR),
    ("starting at", Bound.FLOOR),
    ("from", Bound.FLOOR),
    ("base rate", Bound.EXACT),
    ("base", Bound.EXACT),
    ("flat", Bound.EXACT),
    ("earn", Bound.EXACT),
    ("pays", Bound.EXACT),
    ("paid", Bound.EXACT),
)

#: How far back a modifier may sit and still bind. Measured against the real
#: phrasings: ``Min payout $3.00`` is adjacent, ``earn up to $ 200 per`` puts
#: eleven characters between ``earn`` and the sign. Beyond ~24 the window starts
#: catching the *previous* field's modifier, which is worse than binding nothing.
_MODIFIER_WINDOW = 24


@dataclass(frozen=True, slots=True)
class Match:
    """A quantity found in text, with where it was found.

    ``start``/``end`` index the **normalised** string. Everything downstream
    quotes normalised text too, so there is one coordinate system and no
    opportunity to report a span against the wrong one.
    """

    start: int
    end: int
    text: str


@dataclass(frozen=True, slots=True)
class Money:
    amount: Decimal
    currency: str
    bound: Bound
    span: Match


@dataclass(frozen=True, slots=True)
class ViewCount:
    views: int
    bound: Bound
    span: Match


@dataclass(frozen=True, slots=True)
class Rate:
    """An amount per a stated number of views.

    ``basis_views`` is never normalised to 1000 here. The schema has a field for
    it, the scoring engine reads both, and a parser that divides is a parser
    whose arithmetic has to be trusted in addition to its reading.
    """

    amount: Decimal
    currency: str
    basis_views: int
    bound: Bound
    span: Match


# --- Money ------------------------------------------------------------------

_CURRENCY_SIGNS = {"$": "USD", "€": "EUR", "£": "GBP"}
#: Codes recognised either side of the figure. ``USDT`` before ``USD`` so the
#: longer code wins - the 2026-10-04 measurement caught a local model answering
#: ``USD`` for a brief that said *Payment usdt*, and a prefix match here would
#: have made the same mistake deterministically.
_CURRENCY_CODES = ("USDT", "USDC", "USD", "EUR", "GBP", "CAD", "AUD")

_MONEY = re.compile(
    r"""
    (?:
        (?P<sign>[$€£])\s*(?P<amt1>\d[\d,]*(?:\.\d{1,2})?)
      | (?P<code1>\b(?:USDT|USDC|USD|EUR|GBP|CAD|AUD))\s*(?P<amt2>\d[\d,]*(?:\.\d{1,2})?)
      | (?P<amt3>\d[\d,]*(?:\.\d{1,2})?)\s*(?P<code2>\b(?:USDT|USDC|USD|EUR|GBP|CAD|AUD)\b)
    )
    """,
    re.VERBOSE | re.IGNORECASE,
)


def _decimal(raw: str) -> Decimal | None:
    try:
        return Decimal(raw.replace(",", ""))
    except InvalidOperation:
        return None


#: Words that mark a figure as something other than what is being paid per view:
#: a budget, a remainder, a running total. Kept as a closed list because the
#: first version of this function was far more suspicious than this - it returned
#: ``UNKNOWN`` for *any* preceding word - and that made ``YouTube Per 1K views
#: $1.00`` unclaimable, which is the single most common rate layout on file. The
#: lesson: suspicion has to name what it suspects, or it refuses everything.
_NOT_A_RATE = (
    "remaining",
    "budget",
    "pool",
    "total",
    "spent",
    "balance",
    "left",
    "raised",
    "grabs",
    "still",
)


def _bound_before(text: str, at: int) -> Bound:
    """Read the modifier sitting in front of a quantity.

    ``EXACT`` when nothing in the window qualifies the figure - ``Per 1K views
    $1.00`` states a rate and qualifies it with nothing at all. ``UNKNOWN`` only
    when a word in :data:`_NOT_A_RATE` is there, because those name a figure that
    is money about the campaign rather than money per view, and claiming one as a
    rate would price a campaign at its whole budget.

    A modifier wins over a ``_NOT_A_RATE`` word, so ``Max payout $300`` inside a
    budget block is still read as a cap.
    """
    window = text[max(0, at - _MODIFIER_WINDOW) : at].lower()
    for phrase, bound in _MODIFIERS:
        if phrase in window:
            return bound
    if any(word in window for word in _NOT_A_RATE):
        return Bound.UNKNOWN
    return Bound.EXACT


def find_money(text: str) -> tuple[Money, ...]:
    """Every monetary amount in the text, each with its modifier."""
    found: list[Money] = []
    for m in _MONEY.finditer(text):
        raw = m.group("amt1") or m.group("amt2") or m.group("amt3")
        amount = _decimal(raw or "")
        if amount is None:
            continue
        sign = m.group("sign")
        code = m.group("code1") or m.group("code2")
        currency = _CURRENCY_SIGNS[sign] if sign else (code or "USD").upper()
        found.append(
            Money(
                amount=amount,
                currency=currency,
                bound=_bound_before(text, m.start()),
                span=Match(m.start(), m.end(), m.group(0)),
            )
        )
    return tuple(found)


# --- View counts ------------------------------------------------------------

_VIEWS = re.compile(
    r"(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?P<mag>[kKmM])?\s*(?P<unit>views?|impressions?)?",
)

_MAGNITUDE = {"k": 1_000, "m": 1_000_000}


def _views_from(num: str, mag: str | None) -> int | None:
    value = _decimal(num)
    if value is None:
        return None
    if mag:
        value *= _MAGNITUDE[mag.lower()]
    return int(value)


def find_view_counts(text: str) -> tuple[ViewCount, ...]:
    """View thresholds: ``50,000``, ``100k``, ``1M views``.

    A bare number is only taken as a view count when ``views`` follows it or a
    magnitude suffix is attached. ``Min Views 50,000`` has neither after the
    figure, so the *preceding* words are checked as well - which is also what
    stops ``$3.00`` and ``62 CPM`` being read as audiences.
    """
    found: list[ViewCount] = []
    for m in _VIEWS.finditer(text):
        if not (m.group("unit") or m.group("mag")):
            before = text[max(0, m.start() - 20) : m.start()].lower()
            if "view" not in before:
                continue
        views = _views_from(m.group("num"), m.group("mag"))
        if views is None or views == 0:
            continue
        # A figure immediately preceded by a currency sign is money, not an
        # audience. Cheap to check and it removes the whole class.
        if re.search(r"[$€£]\s*$", text[max(0, m.start() - 3) : m.start()]):
            continue
        found.append(
            ViewCount(
                views=views,
                bound=_bound_before(text, m.start()),
                span=Match(m.start(), m.end(), m.group(0)),
            )
        )
    return tuple(found)


# --- Rates ------------------------------------------------------------------

_RATE_PER = re.compile(
    r"""
    (?P<money>[$€£]\s*\d[\d,]*(?:\.\d{1,2})?)
    \s*(?:/|\bper\b|\bfor\b|\bevery\b)\s*
    (?P<num>\d[\d,]*(?:\.\d+)?)\s*(?P<mag>[kKmM])?\s*(?:views?)?
    """,
    re.VERBOSE | re.IGNORECASE,
)

_RATE_PER_FIRST = re.compile(
    r"""
    \b(?:per|for|every)\s*
    (?P<num>\d[\d,]*(?:\.\d+)?)\s*(?P<mag>[kKmM])?\s*views?
    \s*(?P<money>[$€£]\s*\d[\d,]*(?:\.\d{1,2})?)
    """,
    re.VERBOSE | re.IGNORECASE,
)

_CPM = re.compile(
    r"(?P<money>[$€£]\s*\d[\d,]*(?:\.\d{1,2})?)\s*(?:CPM|cpm)\b",
)


def _rate_from(
    text: str, *, money_raw: str, num: str, mag: str | None, start: int, end: int
) -> Rate | None:
    amount = _decimal(re.sub(r"[^\d.]", "", money_raw))
    basis = _views_from(num, mag)
    if amount is None or basis is None or basis == 0:
        return None
    sign = next((c for c in money_raw if c in _CURRENCY_SIGNS), "$")
    return Rate(
        amount=amount,
        currency=_CURRENCY_SIGNS[sign],
        basis_views=basis,
        bound=_bound_before(text, start),
        span=Match(start, end, text[start:end]),
    )


def find_rates(text: str) -> tuple[Rate, ...]:
    """Rate expressions in any of the three shapes seen on real pages.

    ``$1.00 per 1K views`` and ``$200/100k`` put the money first;
    ``Per 1K views $1.00`` puts it last, which is how contentrewards lays out a
    per-platform table. ``$4.00 CPM`` names its basis in the unit instead, and
    CPM is per *mille* by definition, so the basis is 1000 and not a guess.

    A bare ``62 CPM`` with no currency is **not** matched. It appears on
    contentrewards next to the niche, where it is not the campaign's rate at
    all, and claiming it would put a fabricated price on a campaign. It is left
    to be reported as an unread quantity instead.
    """
    found: list[Rate] = []
    for m in _RATE_PER.finditer(text):
        rate = _rate_from(
            text,
            money_raw=m.group("money"),
            num=m.group("num"),
            mag=m.group("mag"),
            start=m.start(),
            end=m.end(),
        )
        if rate:
            found.append(rate)
    for m in _RATE_PER_FIRST.finditer(text):
        rate = _rate_from(
            text,
            money_raw=m.group("money"),
            num=m.group("num"),
            mag=m.group("mag"),
            start=m.start(),
            end=m.end(),
        )
        if rate:
            found.append(rate)
    for m in _CPM.finditer(text):
        rate = _rate_from(
            text,
            money_raw=m.group("money"),
            num="1",
            mag="k",
            start=m.start(),
            end=m.end(),
        )
        if rate:
            found.append(rate)
    return tuple(sorted(found, key=lambda r: r.span.start))


# --- Named vocabularies -----------------------------------------------------
#
# These two *are* vocabulary, and that is a real limit on generalisation: a
# platform this table does not list cannot be found by shape. It is accepted
# here because the set is small, public and slow-moving, and because the failure
# is safe - an unlisted platform yields no platform, which reads downstream as
# "the brief did not say" and blocks rather than permits.

_PLATFORMS: tuple[tuple[str, str], ...] = (
    (r"youtube\s*shorts", "youtube"),
    (r"\byoutube\b", "youtube"),
    (r"\byt\b", "youtube"),
    (r"\btiktok\b", "tiktok"),
    (r"\btik\s*tok\b", "tiktok"),
    (r"instagram\s*reels", "instagram"),
    (r"\binstagram\b", "instagram"),
    (r"\big\b", "instagram"),
    (r"\breels\b", "instagram"),
    (r"\bfacebook\b", "facebook"),
    (r"\bsnapchat\b", "snapchat"),
    (r"\btwitter\b", "twitter"),
    (r"\bx\.com\b", "twitter"),
)

_PAYMENT_METHODS: tuple[tuple[str, str], ...] = (
    (r"\bpaypal\b", "paypal"),
    (r"\busdt\b", "usdt"),
    (r"\busdc\b", "usdc"),
    (r"\bwise\b", "wise"),
    (r"\bstripe\b", "stripe"),
    (r"\bcrypto\b", "crypto"),
    (r"bank\s*transfer", "bank"),
)


def _find_vocabulary(text: str, table: tuple[tuple[str, str], ...]) -> tuple[str, ...]:
    hits: list[str] = []
    for pattern, canonical in table:
        if re.search(pattern, text, re.IGNORECASE) and canonical not in hits:
            hits.append(canonical)
    return tuple(hits)


#: A URL, loosely. Only needed to know where one *is*, not to parse it.
_URL = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
#: ``Facebook:https://...`` - the name labels a link rather than granting a
#: platform. The colon and the URL together are the signal; a colon alone is not,
#: because ``Platforms: TikTok`` is a real grant with the same punctuation.
_LINK_LABEL = re.compile(r"\s*:\s*(?:https?://|www\.)", re.IGNORECASE)
#: ``X/Twitter Guide``, ``Instagram Reels Guide`` - a listing site's navigation,
#: not the campaign.
_NAV_WORD = re.compile(r"\s*(?:guides?|tutorials?|blog)\b", re.IGNORECASE)


def find_platforms(text: str) -> tuple[str, ...]:
    """Platforms named in the text, canonicalised and deduplicated.

    ``YouTube Shorts`` folds to ``youtube`` because that is what
    ``cros.core.domain.platforms`` matches an account against; the surface form is
    not load-bearing anywhere downstream.

    **A name is not always a permission, and two contexts prove it**, both
    measured on real pages 2026-10-05:

    - inside a URL (``https://x.com/AiXFunded``) - the advertiser's own account
    - labelling a link (``Facebook:https://www.facebook.com/...``) - the same
      thing with the name outside the URL
    - followed by a navigation word (``X/Twitter Guide``) - the listing site's menu

    An occurrence in any of those is skipped, and a platform counts only if some
    occurrence survives. Skipping too much is the safe direction: a platform this
    function misses yields an empty list, which reads downstream as "the brief did
    not say" and blocks rather than permits.

    ⚠️ **It is still unreliable on a full-page scrape, and no pattern fixes that.**
    One clipping.net campaign carries 25 platform occurrences and **every one is
    site chrome** - a menu reading ``TikTok Guide YouTube Shorts Guide`` and
    marketing copy reading ``...to TikTok, YouTube Shorts, Instagram Reels, and
    X``. Requiring a platform to sit near a rate or behind an explicit
    ``Platforms:`` label was tried on 2026-10-05 and **measured worse** -
    contentrewards agreement fell from 80/93 to 78/93 and clipping.net did not
    move off 1/6 - so it was removed rather than kept as plausible-looking code.
    The fix is upstream: scope the scrape to the campaign's own region of the page.
    Until then this field is worth 80/93 where a rate table anchors it and roughly
    a coin-flip where only prose does.
    """
    return tuple(name for _, name in platform_positions(text))


def platform_positions(text: str) -> tuple[tuple[int, str], ...]:
    """Where each platform is first named for real, earliest first.

    **One definition of "a platform is named here", used by both callers.** The
    rate-table reader in :mod:`cros.campaign.parsing.rule_parser` needs the same
    answer :func:`find_platforms` gives, and when it had its own copy the two
    disagreed: the table claimed a rate for ``twitter`` on a clipping.net campaign
    whose platform list - correctly - did not contain it, because only one of the
    two applied the URL and navigation exclusions. A spec that grants no platform
    and prices one is incoherent in a way no single field shows.

    Only the first surviving occurrence of each platform is returned, because the
    rate reader segments on these: a brief mentioning TikTok in prose and again in
    its table would otherwise have its table cut in half at the prose mention.
    """
    chrome = [(m.start(), m.end()) for m in _URL.finditer(text)]

    # **Two passes, because the short alias defeats a one-pass exclusion.** In
    # ``YouTube Shorts Guide`` the long form is followed by ``Guide`` and is
    # skipped - and then ``\byoutube\b`` matches the same words, sees ``Shorts``
    # after it, finds nothing suspicious and lets the platform straight back in.
    # Measured as a failing test 2026-10-05. So every chrome occurrence is
    # collected first, and an occurrence overlapping one is excluded whatever
    # pattern found it: the long form's span contains the short form's.
    occurrences: list[tuple[int, int, str]] = []
    for pattern, canonical in _PLATFORMS:
        for match in re.finditer(pattern, text, re.IGNORECASE):
            after = text[match.end() : match.end() + 24]
            if _LINK_LABEL.match(after) or _NAV_WORD.match(after):
                chrome.append((match.start(), match.end()))
            occurrences.append((match.start(), match.end(), canonical))

    found: list[tuple[int, str]] = []
    for start, _end, canonical in sorted(occurrences):
        if any(name == canonical for _, name in found):
            continue
        if any(low <= start < high for low, high in chrome):
            continue
        found.append((start, canonical))
    return tuple(sorted(found))


def find_payment_methods(text: str) -> tuple[str, ...]:
    return _find_vocabulary(text, _PAYMENT_METHODS)


# --- The audit the whole design rests on ------------------------------------

_ANY_QUANTITY = re.compile(
    r"""
    (?:
        [$€£]\s*\d[\d,]*(?:\.\d{1,2})?
      | \b\d[\d,]*(?:\.\d+)?\s*[kKmM]?\s*(?:views?|impressions?|followers?|CPM|cpm|%)
      | \b\d[\d,]*\s*(?:USDT|USDC|USD|EUR|GBP)\b
    )
    """,
    re.VERBOSE,
)


#: How far apart two unclaimed quantities may sit and still be one passage.
#:
#: Measured on the live base rather than chosen: campaign
#: ``01a0bbdc-a9f8-7ea4-9e85-2985e1c1476e`` listed **18 clauses that are three
#: facts** - a per-platform rate table, a budget line and a title - because a
#: rate table prints a quantity every dozen characters and each one opened its
#: own window. Adjacent windows overlap, overlapping windows are not equal, so
#: the dedupe below never fired and the card said *18 clause(s) are not mapped*
#: about a page with three unread passages on it.
_PASSAGE_GAP: Final[int] = 40

#: Context either side of a passage. Asymmetric on purpose: a quantity is
#: introduced by the words to its left (``Min payout $2.00``) and followed by
#: the next field, so the left side is worth more than the right.
_CONTEXT_LEFT: Final[int] = 28
_CONTEXT_RIGHT: Final[int] = 12

#: Longest quote printed for one passage. A merged rate table can run the width
#: of a page, and a clause nobody finishes reading is the same as no clause.
_QUOTE_MAX: Final[int] = 180


def unclaimed_quantity_spans(text: str, claimed: tuple[Match, ...]) -> tuple[str, ...]:
    """Passages of the text carrying a quantity that no rule consumed.

    This is the function that makes a deterministic parser safe to trust. A
    pattern set is always incomplete, and the dangerous failure is not missing a
    field - it is missing a field *quietly*, so the brief looks fully read and
    the campaign gets scored on a spec with a hole in it.

    So every monetary amount, view figure, follower count, CPM and percentage is
    enumerated independently of the extraction rules, and anything not covered by
    a claimed span is returned. The caller puts these in ``unparsed_clauses``,
    which is what sends the campaign to human review. Adding a pattern later
    makes the list shorter; it never makes a silent spec.

    **One passage, not one quantity per window.** Neighbouring unclaimed
    quantities are merged before anything is quoted, because the unit the
    operator acts on is a passage nobody read, and a rate table is one of those
    however many figures it prints. This is a count the card states out loud -
    *n clause(s) of this brief are not mapped onto the schema* - so inflating it
    sixfold is not cosmetic.

    **And the quote is snapped to whole words.** The windows used to be sliced at
    raw character offsets, which produced ``ampaign TikTok Per 1K views $1.00
    Min p`` on the live base. ``Blocker.detail`` is operator-facing text, and a
    sentence cut mid-word in both directions is not something a person can act
    on. The quantity itself is never cut: where snapping would eat into it, the
    partial word to its left is kept instead.

    Nothing is suppressed here. Every quantity the rules did not claim is still
    in exactly one of the returned passages, which is the whole point of the
    audit - the list gets shorter and more readable, never shorter and quieter.
    """
    unclaimed = [
        (m.start(), m.end())
        for m in _ANY_QUANTITY.finditer(text)
        if not any(c.start <= m.start() and m.end() <= c.end for c in claimed)
    ]
    quotes: list[str] = []
    for start, end, figures in _passages(unclaimed):
        quote = _quote(text, start, end, figures)
        if quote and quote not in quotes:
            quotes.append(quote)
    return tuple(quotes)


def _passages(spans: list[tuple[int, int]]) -> list[tuple[int, int, int]]:
    """Merge spans within ``_PASSAGE_GAP``, carrying how many were merged.

    The count is what keeps a long passage honest once its quote is capped; see
    :func:`_quote`.
    """
    merged: list[tuple[int, int, int]] = []
    for start, end in spans:
        if merged and start - merged[-1][1] <= _PASSAGE_GAP:
            first, last, figures = merged[-1]
            merged[-1] = (first, max(last, end), figures + 1)
            continue
        merged.append((start, end, 1))
    return merged


def _quote(text: str, start: int, end: int, figures: int) -> str:
    """One passage with context, cut on word boundaries and capped in length.

    **A capped quote says how many figures it stands for.** 13 of the 472
    passages on the live base are longer than a readable line, and clipping one
    silently would reintroduce in the quote the exact failure this audit exists
    to prevent in the spec: a brief that looks more read than it is. The
    ellipsis alone says *there is more text*; the count says *there are more
    numbers in it*, which is the part a person has to go and look at.
    """
    left = max(0, start - _CONTEXT_LEFT)
    right = min(len(text), end + _CONTEXT_RIGHT)

    # Forward to the start of a word, back to the end of one. Clamped to the
    # quantity's own span afterwards: a figure printed against the word before
    # it (``payout$150.00``) must keep its digits, and half a word in front of
    # them costs less than half a number inside them.
    while left > 0 and left < start and not text[left - 1].isspace():
        left += 1
    while right < len(text) and right > end and not text[right].isspace():
        right -= 1

    quote = text[left:right].strip()
    if len(quote) > _QUOTE_MAX:
        head = quote[:_QUOTE_MAX].rsplit(" ", 1)[0].rstrip(" ,;:")
        quote = f"{head} ... ({figures} figures in this passage)"
    return quote
