"""The brief's schema, cut into questions a small model can answer.

**Why this file exists.** ``prompt.py`` hands the model one 12,000-character
schema with forty fields and asks it to fill in whatever the brief states.
A hosted frontier model does that well. A local 8B model does not - measured
2026-09-21 on ``llama3.1:8b`` against a real contentrewards page that prints
its rate three times: the monolithic parse returned *every field null* and put
the page's own sentences into ``unparsed_clauses``. Asked the same question
about the same page one topic at a time, the same model, at temperature 0,
returned ``$1.00 per 1k on TikTok / Instagram / YouTube, min 1, max 300, pool
9713, remaining 287`` - every figure correct.

So the wall was never the model's size. It was the size of the question.

Each section below is a small, flat, closed schema:

* **No ``$ref``, no ``pattern``, no nested ``anyOf``.** Ollama compiles
  ``format`` into a constrained-decoding grammar and those are the shapes that
  make the conversion fail - a 400 that ``ollama_llm`` recovers from by
  dropping the grammar entirely, which is the worst case: an unconstrained
  small model.
* **Every property is ``required`` and explicitly nullable.** A schema with no
  required fields lets the model answer ``{}`` and satisfy the grammar, which
  is exactly what it did. Requiring the key and allowing ``null`` forces the
  model to visit each question and *say* it is not stated.
* **Enums are closed lists**, so a platform name is decided by the grammar
  rather than by a string comparison downstream.

The instruction on every section is the rule from ``prompt.py``, unchanged and
deliberately repeated per call: record only what the page states. A section is
one call, and the model sees that rule in every one of them.

Merging is dumb on purpose. A section maps its answer onto keys of the
``RulesSpec`` dict and does nothing else - no arithmetic, no cross-field
inference, no filling one section's gap from another's answer. Whatever the
model did not state stays absent, and ``RulesSpec``'s own validators are what
decide whether the assembled whole is coherent.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from cros.core.logging import get_logger

logger = get_logger(__name__)

#: Bumped independently of ``PARSER_VERSION``: a spec produced by these
#: questions is not the same artefact as one produced by the monolithic prompt,
#: and the parse cache is keyed on the version, so they must not collide.
#:
#: ``s1.1`` (2026-09-25): the payout section asks for the rate's printed unit
#: and the division happens in code. Every spec read under ``s1.0`` from a page
#: quoting "per 100k" holds a rate a hundred times too high, and the cache is
#: keyed on this string - so without the bump, re-reading such a brief would
#: hand the wrong figure straight back and the fix would reach nothing already
#: on file.
SECTIONED_PARSER_VERSION: Final[str] = "s1.1"

#: Prepended to every section. The rule models break is the rule that gets
#: repeated in every single call rather than once at the top of a long one.
_COMMON_RULES: Final[str] = """\
You read one advertising campaign page and answer one narrow question about it.

Rules, in order of importance:
1. Record only what the page actually states. If it does not state something,
   answer null (or an empty list). Never infer, never apply an industry norm,
   never round to a number that looks right.
2. Money is a bare number with no currency symbol and no thousands separator.
3. Copy text verbatim when asked for text. Do not summarise it.
4. Answer with one JSON object and nothing else - no prose, no markdown fence.
"""


def _string_list(description: str) -> dict[str, Any]:
    return {"type": "array", "items": {"type": "string"}, "description": description}


def _nullable(kind: str, description: str) -> dict[str, Any]:
    return {"type": [kind, "null"], "description": description}


#: The platform names CROS publishes to - ``core.domain.platforms``' own
#: vocabulary. ``other`` is in the schemas and never in a spec: it exists so the
#: grammar can let the model say "not one of yours" instead of forcing it to
#: pick the nearest name.
_OUR_PLATFORMS: Final[frozenset[str]] = frozenset({"tiktok", "instagram", "youtube"})


def _warn(spec: dict[str, Any], message: str) -> None:
    """Add a parser warning from inside a merge, keeping the ones already there."""
    existing = tuple(spec.get("parser_warnings") or ())
    if message not in existing:
        spec["parser_warnings"] = (*existing, message)


def _tokens(values: object, *, prefix: str) -> list[str]:
    """The entries that are written the way this list's entries are written.

    An entry with the wrong sigil is dropped rather than repaired: prepending
    the right one would be deciding that "ren.y.c" was meant as a hashtag, and
    a required hashtag nobody asked for fails every post.
    """
    if not isinstance(values, list):
        return []
    return [
        value.strip()
        for value in values
        if isinstance(value, str) and value.strip().startswith(prefix)
    ]


@dataclass(frozen=True, slots=True)
class Section:
    """One question, its schema, and where its answer belongs in the spec.

    ``merge`` receives the spec being assembled and the model's answer for this
    section. It mutates the spec dict in place. It is allowed to drop a value
    it cannot use, and is not allowed to invent one.
    """

    name: str
    instruction: str
    schema: dict[str, Any]
    #: ``(spec, answer, page)``. The page is passed so a merge can check an
    #: answer against the words it is supposed to have come from - see
    #: ``_merge_publication``, where that is the only thing standing between a
    #: chart's axis labels and a campaign with an invented start date.
    merge: Callable[[dict[str, Any], dict[str, Any], str], None]
    #: Small answers get small budgets: a runaway generation on a local model
    #: is minutes, not cents.
    max_output_tokens: int = 768

    def system_prompt(self) -> str:
        return f"{_COMMON_RULES}\n{self.instruction}"


# ---------------------------------------------------------------------------
# 1. Payout - the section that decides whether the campaign is worth anything
# ---------------------------------------------------------------------------

_PAYOUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "payout_model": {
            "type": "string",
            "enum": [
                "PER_THOUSAND_VIEWS",
                "FLAT_PER_POST",
                "PER_ACCEPTED_SUBMISSION",
                "TIERED",
                "UNKNOWN",
            ],
            "description": "How creators are paid. UNKNOWN if the page does not say.",
        },
        "currency": _nullable("string", "Three-letter code, e.g. USD. null if not stated."),
        "rate": _nullable(
            "number",
            "The amount printed beside the rate, copied exactly as written and "
            "NOT converted to any other unit. For 'earn up to $80 per 100k "
            "views' this is 80. null if the rate differs per platform.",
        ),
        "rate_per_views": _nullable(
            "integer",
            "How many views that amount is printed against, exactly as written: "
            "1000 for 'per 1,000 views', 100000 for 'per 100k views', 1000000 "
            "for 'per 1M views'. null if the page states no rate.",
        ),
        "platform_rates": {
            "type": "array",
            "description": "One entry per platform when the page prints a rate for each.",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "platform": {
                        "type": "string",
                        "enum": ["tiktok", "instagram", "youtube", "other"],
                        "description": (
                            "'other' for any platform not in this list - "
                            "facebook, snapchat, x, a website. Never map one "
                            "platform's figures onto another's name."
                        ),
                    },
                    "rate": {
                        "type": "number",
                        "description": (
                            "The amount printed for this platform, copied exactly "
                            "as written and NOT converted to any other unit."
                        ),
                    },
                    "rate_per_views": _nullable(
                        "integer",
                        "How many views this platform's amount is printed "
                        "against: 1000 for 'per 1,000 views', 100000 for 'per "
                        "100k'. null when the page prints no unit for it.",
                    ),
                    "minimum_payout": _nullable("number", "Smallest amount paid out."),
                    "per_creator_cap": _nullable("number", "Most one creator can earn."),
                    "minimum_views": _nullable("integer", "Views below which nothing is paid."),
                },
                "required": [
                    "platform",
                    "rate",
                    "rate_per_views",
                    "minimum_payout",
                    "per_creator_cap",
                    "minimum_views",
                ],
            },
        },
        "pool_total": _nullable("number", "Total budget across all creators."),
        "minimum_payout": _nullable("number", "Smallest amount paid out, if one figure."),
        "per_creator_cap": _nullable("number", "Most one creator can earn, if one figure."),
        "minimum_views": _nullable("integer", "Views below which nothing is paid."),
        "payment_delay_days": _nullable("integer", "Days between approval and payment."),
        "tiers": {
            "type": "array",
            "description": "A payout ladder, ascending. Empty unless the page prints bands.",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "min_views": {"type": "integer"},
                    "rate": {"type": "number"},
                },
                "required": ["min_views", "rate"],
            },
        },
        "tier_basis": {
            "type": "string",
            "enum": ["MARGINAL", "WHOLE_AMOUNT", "UNKNOWN"],
            "description": (
                "MARGINAL: views inside each band earn that band's rate. "
                "WHOLE_AMOUNT: the band reached sets the rate for every view. "
                "UNKNOWN unless the page says which - never guess this one."
            ),
        },
    },
    "required": [
        "payout_model",
        "currency",
        "rate",
        "platform_rates",
        "pool_total",
        "minimum_payout",
        "per_creator_cap",
        "minimum_views",
        "payment_delay_days",
        "tiers",
        "tier_basis",
    ],
}

_PAYOUT_INSTRUCTION = """\
Extract the payout terms.

A clipping page usually prints a block per platform: "TikTok / Per 1K views
$1.00 / Min payout $1.00 / Max payout $300.00". That is one entry in
platform_rates per platform, with rate=1.00, minimum_payout=1.00 and
per_creator_cap=300.00 - not free text. Leave `rate` null when you fill
platform_rates.

One entry per platform, and each platform at most once. A page also paying on
facebook, snapchat, X or a website gets an entry whose platform is "other" -
never that platform's figures under one of the other three names, and never a
second entry for a platform already listed.

"Budget $9,713 / $287 remaining" means pool_total is 9713. The remaining figure
is not asked for; do not put it anywhere.

minimum_views is a threshold below which a clip earns NOTHING - a page saying
"paid from 30,000 views". "Per 1K views" is the unit the rate is quoted in, not
a threshold: a page that says "$1.00 per 1K views" and nothing else has
minimum_views null. This is the single most expensive field to invent, because
a floor that is not really there makes a reachable campaign look unreachable.

tiers is for a page that prints BANDS, each with its own different rate:
"$0.50/1k to 100k views, then $1.50/1k". A single flat rate is not a ladder -
answer an empty array. Never manufacture bands to fill the field, and never
repeat one rate across several thresholds.

tier_basis is the one field never to guess. Unless the page states which
reading applies, answer UNKNOWN.
"""


#: The most a clipping campaign plausibly pays for a thousand views. Real ones
#: on file sit between 0.50 and 2.50; this is an order of magnitude above the
#: top of that, so it refuses nothing a real brief has ever said.
#:
#: It exists because the failure it catches is silent and expensive: a rate left
#: in "per 100k" units is a hundred times the truth, and it lands on the card
#: where the operator's eye goes first. Refusing is the conservative direction -
#: an unquantified payout parks the campaign for a human, which is what CROS
#: already does with a brief that states no rate at all.
_IMPLAUSIBLE_PER_THOUSAND: Final[Decimal] = Decimal("25")

#: What a rate is quoted against when the page prints an amount and no unit.
#: Assumed rather than refused, because it is what every brief parsed before
#: 2026-09-25 meant and what the schema's own wording said - and because the
#: ceiling above catches the case where the assumption is wrong by a hundred.
_DEFAULT_BASIS_VIEWS: Final[int] = 1000


def per_thousand(amount: object, basis: object) -> tuple[Decimal, int] | None:
    """One rate, in views-per-thousand, with the unit it was printed against.

    **The model reads the unit; this does the arithmetic.** Measured 2026-09-25
    against clipping.net, whose pages all quote "earn up to $80 per 100k views":
    llama3.1:8b converted that to 0.80 correctly on six campaigns out of eleven
    and left 80, 60 and 50 standing on the other five - a hundred times the true
    rate, on the figure every downstream number is built from. Not a prompt that
    needed sharpening: dividing by a hundred is not a thing to ask a model to do
    once per brief and trust each time.

    So the schema now asks for the two facts printed on the page - the amount
    and the views it is printed against - and the division happens here, once,
    the same way for every brief. ``None`` when the answer cannot be used, which
    leaves the payout unquantified and sends the campaign to a human.
    """
    if isinstance(amount, bool) or not isinstance(amount, int | float | Decimal | str):
        return None
    try:
        quoted = Decimal(str(amount))
    except (InvalidOperation, ValueError):
        return None
    if not quoted.is_finite() or quoted < 0:
        return None

    views = _DEFAULT_BASIS_VIEWS
    if not isinstance(basis, bool) and isinstance(basis, int) and basis > 0:
        views = basis

    per_thousand = (quoted * 1000 / Decimal(views)).normalize()
    if per_thousand > _IMPLAUSIBLE_PER_THOUSAND:
        logger.warning(
            "parse.rate_implausible",
            quoted=str(quoted),
            per_views=views,
            per_thousand=str(per_thousand),
            remediation=(
                "the page's rate was not understood in the unit it was printed "
                "in; the payout is left unquantified so a human reads the brief"
            ),
        )
        return None
    return per_thousand, views


def _platform_rates(spec: dict[str, Any], value: object) -> list[dict[str, Any]]:
    """One entry per platform CROS publishes to, and nothing else.

    **Two failures, both measured on 2026-09-21 against the same real page.**
    The Yomi Denzel campaign prints four platforms - Instagram $1.00, TikTok
    $1.00, YouTube $1.00 and **facebook $0.75**. The enum offered three, so the
    grammar left llama3.1:8b no way to say "facebook", and it filed facebook's
    $0.75 under ``instagram``. The spec then claimed Instagram pays both 1.00
    and 0.75, and ``PayoutTerms`` took the lower as the campaign's rate.

    So the grammar *caused* the wrong figure. ``domain.platforms`` has stated
    the rule since the first real brief - "a platform that is nearly the right
    one is the wrong one" - and a closed enum with no escape hatch forces
    exactly that mistake. ``other`` is the escape hatch, and this is where it is
    spent:

    * a rate for a platform CROS does not publish to is **dropped and named**.
      It is real money on a real page and it is not money CROS can earn, so
      recording it as one of ours would overstate the campaign, and dropping it
      silently would hide why the page's own figures do not add up.
    * a platform named twice is a **contradiction**, not extra information. The
      lowest rate is kept, because every other tie in this codebase is broken in
      the direction that cannot overstate what a campaign pays, and the operator
      is told the page was read two ways.
    """
    if not isinstance(value, list):
        return []
    entries = [rate for rate in value if isinstance(rate, dict)]
    kept: dict[str, dict[str, Any]] = {}
    dropped: set[str] = set()
    for entry in entries:
        platform = entry.get("platform")
        if not isinstance(platform, str) or platform not in _OUR_PLATFORMS:
            if isinstance(platform, str) and platform:
                dropped.add(platform)
            continue
        cleaned = {k: v for k, v in entry.items() if v is not None}
        # Same conversion as the single rate, for the same reason: a page that
        # prints "$80 per 100k" per platform misleads exactly as badly as one
        # that prints it once. An entry whose rate cannot be trusted is dropped
        # rather than kept at face value - ``PlatformRate`` requires a rate, and
        # a wrong one here would be taken as the campaign's own by
        # ``_rate_from_platforms``.
        converted = per_thousand(cleaned.get("rate"), cleaned.pop("rate_per_views", None))
        if converted is None:
            continue
        cleaned["rate"], cleaned["rate_basis_views"] = converted
        seen = kept.get(platform)
        if seen is None:
            kept[platform] = cleaned
            continue
        _warn(
            spec,
            f"The page was read as stating two different rates for {platform}; "
            "the lower one is recorded.",
        )
        if _as_float(cleaned.get("rate")) < _as_float(seen.get("rate")):
            kept[platform] = cleaned
    if dropped:
        _warn(
            spec,
            "The page also pays on "
            + ", ".join(sorted(dropped))
            + ", which CROS does not publish to; those rates are not in this spec.",
        )
    return list(kept.values())


def _as_float(value: object) -> float:
    """The rate as a number, with anything unreadable sorting last."""
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return float("inf")


def _merge_payout(spec: dict[str, Any], answer: dict[str, Any], page: str) -> None:
    payout: dict[str, Any] = {}
    model_type = answer.get("payout_model")
    if isinstance(model_type, str) and model_type:
        payout["model_type"] = model_type
    if isinstance(answer.get("currency"), str) and len(str(answer["currency"])) == 3:
        payout["currency"] = str(answer["currency"]).upper()

    rates = _platform_rates(spec, answer.get("platform_rates"))
    if rates:
        payout["platform_rates"] = rates
    elif answer.get("rate") is not None:
        converted = per_thousand(answer["rate"], answer.get("rate_per_views"))
        if converted is not None:
            payout["rate"], payout["rate_basis_views"] = converted

    for key in (
        "pool_total",
        "minimum_payout",
        "per_creator_cap",
        "minimum_views",
        "payment_delay_days",
    ):
        if answer.get(key) is not None:
            payout[key] = answer[key]

    # **A ladder is only a ladder under a TIERED payout**, which is
    # ``PayoutTerms``' own invariant, and enforcing it here rather than letting
    # the model's answer through is what keeps one bad array from costing the
    # whole parse. Measured 2026-09-21: asked for tiers on a flat $1/1k page,
    # llama3.1:8b filled the required array with nine invented bands at powers
    # of ten, all at the flat rate. ``RulesSpec`` rejected the assembled spec,
    # correctly, and every other section's correct answer went down with it.
    tiers = [t for t in answer.get("tiers") or [] if isinstance(t, dict)]
    if tiers and payout.get("model_type") == "TIERED":
        payout["tiers"] = tiers
        basis = answer.get("tier_basis")
        payout["tier_basis"] = basis if isinstance(basis, str) and basis else "UNKNOWN"

    if payout:
        spec["payout"] = payout


# ---------------------------------------------------------------------------
# 2. Content - what the clip itself has to be
# ---------------------------------------------------------------------------

_CONTENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "min_duration_s": _nullable("integer", "Shortest clip allowed, in seconds."),
        "max_duration_s": _nullable("integer", "Longest clip allowed, in seconds."),
        "required_hashtags": _string_list("Hashtags every post must carry, with the #."),
        "forbidden_hashtags": _string_list("Hashtags posts must not carry."),
        "required_mentions": _string_list("Accounts every post must tag, with the @."),
        "required_cta": _nullable("string", "A call to action the post must carry, verbatim."),
        "required_disclosure": _nullable("string", "A paid-partnership disclosure, verbatim."),
        "forbidden_content": _string_list("Things the page forbids showing or saying."),
        "music_usage": _nullable("string", "What the page says about which audio to use."),
        "watermark_required": _nullable("boolean", "Whether a watermark or logo is mandatory."),
        "modification_policy": {
            "type": "string",
            "enum": [
                "NO_MODIFICATION",
                "EDITING_ALLOWED",
                "EDITING_REQUIRED",
                "UNKNOWN",
            ],
            "description": "What the page allows doing to the source footage.",
        },
    },
    "required": [
        "min_duration_s",
        "max_duration_s",
        "required_hashtags",
        "forbidden_hashtags",
        "required_mentions",
        "required_cta",
        "required_disclosure",
        "forbidden_content",
        "music_usage",
        "watermark_required",
        "modification_policy",
    ],
}

_CONTENT_INSTRUCTION = """\
Extract what the page requires of the clip itself.

"tag @ren.y.c" is one required_mention: "@ren.y.c". "Add link in bio
<url>" is a required_cta, copied verbatim. "Use the official sound" is
music_usage.

A hashtag begins with "#" and a mention begins with "@". They are different
lists and nothing belongs in both: "@ren.y.c" is a mention and is not a
required hashtag. A page requiring no hashtags gets an empty array.

modification_policy is EDITING_REQUIRED only if the page says the footage must
be edited, NO_MODIFICATION only if it says it must be posted untouched, and
UNKNOWN whenever the page is silent - being asked to make clips is not a
statement about editing.

allowed_content_types is deliberately not asked for here.
"""


def _merge_content(spec: dict[str, Any], answer: dict[str, Any], page: str) -> None:
    content: dict[str, Any] = {}
    for key in (
        "min_duration_s",
        "max_duration_s",
        "required_cta",
        "required_disclosure",
        "music_usage",
        "watermark_required",
    ):
        if answer.get(key) is not None:
            content[key] = answer[key]
    for key in ("required_hashtags", "forbidden_hashtags"):
        # **A hashtag starts with '#'.** Not a guess about the brief - a
        # statement about the notation, and the cheapest possible guard on the
        # commonest confusion: asked for the tags a post must carry,
        # llama3.1:8b answered "@ren.y.c" in both the hashtag list and the
        # mention list. A mention enforced as a hashtag is a post that fails QC
        # for missing text that was never required.
        content[key] = _tokens(answer.get(key), prefix="#") or []
    content["required_mentions"] = _tokens(answer.get("required_mentions"), prefix="@") or []
    forbidden = [v.strip() for v in answer.get("forbidden_content") or [] if isinstance(v, str)]
    kept_forbidden = [v for v in forbidden if v]
    if kept_forbidden:
        content["forbidden_content"] = kept_forbidden
    content = {k: v for k, v in content.items() if v not in ((), [], None)}
    policy = answer.get("modification_policy")
    if isinstance(policy, str) and policy and policy != "UNKNOWN":
        content["modification_policy"] = policy
    if content:
        spec["content"] = content


# ---------------------------------------------------------------------------
# 3. Publication - where and when it may be posted
# ---------------------------------------------------------------------------

_PUBLICATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "allowed_platforms": {
            "type": "array",
            "items": {
                "type": "string",
                "enum": ["tiktok", "instagram", "youtube", "other"],
            },
            "description": "Platforms the page says clips may be posted on.",
        },
        "max_posts_per_account": _nullable("integer", "Cap on posts from one account."),
        "max_posts_per_day": _nullable("integer", "Cap on posts per day."),
        "starts_at": _nullable("string", "ISO-8601 date the campaign opens."),
        "ends_at": _nullable("string", "ISO-8601 date the campaign closes."),
        "submission_deadline": _nullable("string", "ISO-8601 date submissions close."),
        "submission_url": _nullable("string", "Where finished clips are submitted."),
        "requires_original_account": _nullable(
            "boolean", "Whether posts must come from the creator's own account."
        ),
    },
    "required": [
        "allowed_platforms",
        "max_posts_per_account",
        "max_posts_per_day",
        "starts_at",
        "ends_at",
        "submission_deadline",
        "submission_url",
        "requires_original_account",
    ],
}

_PUBLICATION_INSTRUCTION = """\
Extract where and when clips may be posted.

"TikTok, Instagram Reels, and YouTube Shorts" is
["tiktok", "instagram", "youtube"]. A platform that only appears in a payout
block still counts as allowed.

Dates stay as the ISO-8601 the page implies. A relative date such as "next
Friday" is not resolvable here - answer null for it.
"""


#: A four-digit year, for the date guard below.
_YEAR = re.compile(r"(?:19|20)\d{2}")


def _dated(value: object, page: str) -> str | None:
    """A date, but only if the page actually prints its year.

    **The guard exists because of one measured invention.** The REN.Y.C page
    ends with a views-over-time chart whose axis reads "Sep 13 Sep 15 Sep 17
    Sep 19". Asked when the campaign opens, llama3.1:8b answered
    ``2023-09-13`` - a real ISO date, in the right field, with a year the page
    never printed and which is not even this year. Nothing downstream could
    have caught it: a start date is exactly the kind of value that looks
    parsed.

    So a date survives only if its year appears in the page. That is a check on
    the evidence rather than a judgement about the date, it costs a legitimate
    "September 13" nothing whenever the page writes the year with it, and it
    refuses precisely the case where the model supplied the half the page did
    not.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    years = set(_YEAR.findall(text))
    if not years:
        # No year to check, so no year was claimed. ``PublicationRules`` keeps
        # dates as text for this reason; a partial date is the page's own
        # imprecision rather than the parser's invention.
        return text
    return text if all(year in page for year in years) else None


def _merge_publication(spec: dict[str, Any], answer: dict[str, Any], page: str) -> None:
    publication: dict[str, Any] = {}
    platforms = [
        p
        for p in answer.get("allowed_platforms") or []
        if isinstance(p, str) and p in _OUR_PLATFORMS
    ]
    if platforms:
        publication["allowed_platforms"] = sorted(set(platforms))
    for key in ("starts_at", "ends_at", "submission_deadline"):
        dated = _dated(answer.get(key), page)
        if dated is not None:
            publication[key] = dated
    for key in (
        "max_posts_per_account",
        "max_posts_per_day",
        "submission_url",
        "requires_original_account",
    ):
        if answer.get(key) is not None:
            publication[key] = answer[key]
    if publication:
        spec["publication"] = publication


# ---------------------------------------------------------------------------
# 4. Audience - who is allowed to enter
# ---------------------------------------------------------------------------

_AUDIENCE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "countries": _string_list("ISO 3166-1 alpha-2 codes the page restricts entry to."),
        "languages": _string_list("Languages the page requires."),
        "niches": _string_list("Content niches or categories the page names."),
        "min_followers": _nullable("integer", "Smallest following allowed to enter."),
        "max_followers": _nullable("integer", "Largest following allowed to enter."),
        "min_account_age_days": _nullable("integer", "How old an account must be."),
    },
    "required": [
        "countries",
        "languages",
        "niches",
        "min_followers",
        "max_followers",
        "min_account_age_days",
    ],
}

_AUDIENCE_INSTRUCTION = """\
Extract the requirements a creator must meet to enter.

These are entry conditions on the creator, not descriptions of the brand's
audience. "REN.Y.C has a dedicated online following" is not a min_followers.
A page that states no entry conditions gets empty lists and nulls, which is the
common and correct answer.
"""


def _merge_audience(spec: dict[str, Any], answer: dict[str, Any], page: str) -> None:
    audience: dict[str, Any] = {}
    for key in ("countries", "languages", "niches"):
        values = [v for v in answer.get(key) or [] if isinstance(v, str) and v.strip()]
        if values:
            audience[key] = values
    for key in ("min_followers", "max_followers", "min_account_age_days"):
        if answer.get(key) is not None:
            audience[key] = answer[key]
    if audience:
        spec["audience"] = audience


# ---------------------------------------------------------------------------
# 5. Identity, and the clauses nothing above could hold
# ---------------------------------------------------------------------------

_SUMMARY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "advertiser": _nullable("string", "Who is paying for the campaign."),
        "category": _nullable("string", "One or two words for the sector, e.g. Music, Fintech."),
        "summary": _nullable("string", "One sentence saying what the clipper is asked to make."),
        "unparsed_clauses": _string_list(
            "Sentences carrying an obligation that none of the earlier questions "
            "could hold. Verbatim, one per entry."
        ),
    },
    "required": ["advertiser", "category", "summary", "unparsed_clauses"],
}

_SUMMARY_INSTRUCTION = """\
Name the campaign, then list what was left over.

You have already been asked, in separate questions, about: the payout, the
clip's own requirements (tags, mentions, CTA, duration, music, editing), where
and when it may be posted, and who may enter. Do NOT repeat any of that here.

advertiser is who is paying. A title of the form "<Campaign> by <Name>" names
them: "REN.Y.C Music Clipping by Propaganda" has advertiser "Propaganda".

unparsed_clauses is for a sentence that places an obligation on the clipper and
fits none of those questions. Leave a sentence OUT if any part of it is a
payout figure, a tag, a mention, a call to action, a platform, a date, a
duration, an instruction about which audio to use, or a condition on who may
enter - all of those were already asked for, and repeating them here is what
sends a fully-understood campaign to a human for no reason. Navigation text,
leaderboards, view counts and chart labels are not obligations either. An empty
list is a perfectly good answer and is the right one for most pages.
"""


def _already_held(clause: str, spec: dict[str, Any]) -> bool:
    """Whether an earlier section already captured what this clause says.

    ``unparsed_clauses`` is not decoration: a non-empty list makes
    ``requires_human_review()`` true, so a leftover that merely restates a
    captured field parks a fully-understood campaign in front of a person. The
    instruction asks the model not to do it; this is what happens when it does
    anyway, which on a local model is often.

    Containment only, and in one direction: the clause must contain a value
    some other section already holds. That is evidence the same words were read
    twice, not a judgement that the clause is unimportant.
    """
    content = spec.get("content") or {}
    held: list[str] = []
    for key in ("required_cta", "music_usage", "required_disclosure"):
        value = content.get(key)
        if isinstance(value, str) and len(value.strip()) > 8:
            held.append(value.strip())
    for key in ("required_mentions", "required_hashtags"):
        held.extend(v for v in content.get(key) or [] if isinstance(v, str) and len(v) > 3)
    return any(value in clause for value in held)


def _merge_summary(spec: dict[str, Any], answer: dict[str, Any], page: str) -> None:
    for key in ("advertiser", "category", "summary"):
        value = answer.get(key)
        if isinstance(value, str) and value.strip():
            spec[key] = value.strip()
    clauses = [c.strip() for c in answer.get("unparsed_clauses") or [] if isinstance(c, str)]
    kept = [c for c in clauses if c and not _already_held(c, spec)]
    if kept:
        spec["unparsed_clauses"] = kept


#: The order is the order they are asked in, and it is not arbitrary: payout
#: first because it is the one section whose absence makes everything after it
#: moot, and the leftovers last because that question is phrased in terms of
#: what the earlier ones already covered.
SECTIONS: Final[tuple[Section, ...]] = (
    Section("payout", _PAYOUT_INSTRUCTION, _PAYOUT_SCHEMA, _merge_payout, max_output_tokens=1024),
    Section("content", _CONTENT_INSTRUCTION, _CONTENT_SCHEMA, _merge_content),
    Section("publication", _PUBLICATION_INSTRUCTION, _PUBLICATION_SCHEMA, _merge_publication),
    Section("audience", _AUDIENCE_INSTRUCTION, _AUDIENCE_SCHEMA, _merge_audience),
    Section("summary", _SUMMARY_INSTRUCTION, _SUMMARY_SCHEMA, _merge_summary, 1024),
)
