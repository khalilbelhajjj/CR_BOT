"""Prompt and schema for turning a brief into a ``RulesSpec`` (SPEC 16.2).

The JSON schema handed to the model is generated from ``RulesSpec`` itself, not
written out by hand. A hand-copied schema drifts the first time a field is
added, and the drift is silent: the model keeps answering in the old shape and
the new field is quietly never populated.

The instructions are dominated by one rule, repeated because it is the rule
models break: **do not fill in what the brief does not say.** A guessed rate, a
guessed deadline or an assumed permission is worse than an absent one, because
absence is visible downstream and a plausible invention is not.
"""

from __future__ import annotations

from typing import Any, Final

from cros.core.domain.rules_spec import RulesSpec

#: Bumped when the schema or the instructions change: the parse cache is
#: keyed on (parser_version, content_hash), so a brief already read under
#: the old prompt has to be read again rather than served a spec that
#: could not have contained a ladder.
#:
#: ``1.3`` (2026-09-25): the rate is copied as printed and converted in code,
#: so a spec read under ``1.2`` from a page quoting "per 100k" can hold a rate
#: a hundred times too high.
PARSER_VERSION: Final[str] = "1.3"


def rules_schema() -> dict[str, Any]:
    """The JSON schema the model must answer in."""
    return RulesSpec.model_json_schema()


SYSTEM_PROMPT: Final[str] = """\
You convert an advertising campaign brief into a structured RulesSpec.

The single rule that matters: record only what the brief actually states.

- If the brief does not state a field, leave it out. Do not infer it, do not
  carry over an industry norm, do not use a round number that "looks right".
- If a sentence carries an obligation you cannot express in the schema, copy it
  verbatim into `unparsed_clauses`. That list is how a human learns there was
  something you could not represent, so an empty list is a claim that the whole
  brief fit.
- If you understood a clause but are unsure you read it correctly, say so in
  `parser_warnings` and still fill the field.
- Money is a number without a currency symbol; put the currency in
  `payout.currency` as a three-letter code.
- Dates stay as the ISO-8601 strings the brief implies. Do not convert time
  zones and do not resolve relative dates such as "next Friday" - put those in
  `unparsed_clauses`.
- `rights_grant` is only for an explicit statement that you may use, clip or
  republish the advertiser's material. An instruction to make clips is not a
  rights grant. If in doubt, leave it null.
- A ladder goes in `payout.tiers`, ascending, with `payout.model_type` set to
  TIERED and no `payout.rate`. `payout.tier_basis` is the one field never to
  guess: MARGINAL means views inside each band earn that band's rate, and
  WHOLE_AMOUNT means the band reached sets the rate for every view. The same
  ladder pays very differently under the two, so unless the brief makes it
  explicit leave it UNKNOWN and copy the sentence into `unparsed_clauses`.
- **A brief that pays differently per platform goes in
  `payout.platform_rates`, one entry each, and NOT in `unparsed_clauses`.**
  "TikTok $1.75/1k min $3.50, Instagram $1.50/1k min $4.50" is two entries with
  their own rate and minimum. This is the normal shape of a clipping campaign,
  and copying those lines into `unparsed_clauses` - which is what there was no
  field for before - leaves the payout unquantified and parks a campaign whose
  terms were perfectly clear. Leave `payout.rate` empty when you fill this.
- **Copy the rate as printed and say what it is printed against. Never convert
  it.** A page reading "earn up to $80 per 100k views" is `payout.rate` 80 and
  `payout.rate_basis_views` 100000 - not 0.80, and not 80 with the unit left
  out. Measured 2026-09-25: asked to do that division itself, llama3.1:8b got
  it right on six real campaigns out of eleven and left the other five at a
  hundred times the true rate. The division is done in code, the same way every
  time, from the two figures the page actually prints. Same rule inside
  `payout.platform_rates`: each entry carries the amount as written and the
  views it is written against.
- `content.allowed_content_types` is only for types the brief explicitly
  permits. An empty list means the brief was silent, which downstream is read
  as "not permitted", so never populate it to be helpful.

Answer with a single JSON object matching the supplied schema. No prose, no
markdown fence, no commentary.
"""


def render_user_prompt(
    *, title: str, raw_brief: str, advertiser: str | None, url: str | None
) -> str:
    """Build the user message for one campaign."""
    return "\n\n".join(
        [
            f"TITLE:\n{title}",
            f"ADVERTISER:\n{advertiser or '(not stated)'}",
            f"SOURCE URL:\n{url or '(not stated)'}",
            f"BRIEF (verbatim):\n{raw_brief}",
        ]
    )
