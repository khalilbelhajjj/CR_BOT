"""The deterministic first layer of the EthicalGate (SPEC 5.2).

Pure functions over text and a policy. No model, no network, no clock - which
is what makes this layer trustworthy: it returns the same verdict for the same
input on every machine, forever, and it keeps working when the LLM provider is
down.

It runs *first* for two reasons. A deterministic REJECT costs nothing and stops
the campaign before a paid call is made. And a verdict reached without a model
is a verdict no model can talk us out of.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from cros.core.domain.enums import Verdict
from cros.core.ethical.models import DeterministicOutcome
from cros.core.policies.loader import EthicalPolicy


def screening_text(*parts: str | None) -> str:
    """Join the fields a campaign is screened on into one haystack.

    Title and brief are screened together rather than separately: a brief that
    stays clean while the title says "casino bonus" is still a gambling
    campaign, and either field alone would miss it.
    """
    return "\n".join(part for part in parts if part)


#: What a masked hashtag is replaced by. ASCII, because this file is read on
#: a Windows console. A placeholder rather than an empty
#: string so that the surrounding words keep their word boundaries: deleting
#: ``#crypto`` from ``no #crypto tags`` would leave ``no  tags``, and a pattern
#: anchored on the words either side would then match text nobody wrote.
_MASK = "#__"


def mask_forbidden_tags(text: str, forbidden: Iterable[str]) -> tuple[str, tuple[str, ...]]:
    """Blank out the hashtags the brief itself tells us never to use.

    The false positive this exists for is not exotic - it is the common case.
    A brief that says *"do not use #crypto"* is a brief that has decided
    against crypto, and the deterministic layer read the word and parked the
    campaign for a human, who then had no way to say "I looked, it is fine".
    Real briefs list what they forbid, and what a brief forbids is exactly
    where sensitive words live, so this fires constantly.

    Two things make the narrowing safe rather than a hole:

    * Only the **hashtag token** is masked, and only where the brief listed it
      as forbidden. Prose is untouched, so a genuine crypto campaign that also
      forbids ``#crypto`` still matches on every other mention and still parks.
    * Only the *deterministic* layer reads the masked text. The model is shown
      the brief exactly as written, because a model that cannot see a word
      cannot reason about it - and this layer is a pattern list, not a reader.

    Returns the text to match against and the tags actually masked, which the
    verdict records: a narrowing nobody can see in the audit trail is one
    nobody can check.
    """
    masked: list[str] = []
    for term in forbidden:
        tag = term.strip().lstrip("#").strip()
        if not tag:
            continue
        pattern = re.compile(rf"#{re.escape(tag)}\b", re.IGNORECASE)
        text, count = pattern.subn(_MASK, text)
        if count:
            masked.append(f"#{tag}")
    return text, tuple(masked)


def evaluate(
    text: str,
    policy: EthicalPolicy,
    *,
    forbidden_tags: Iterable[str] = (),
    cleared_categories: Iterable[str] = (),
) -> DeterministicOutcome:
    """Match ``text`` against every category in ``policy``.

    All categories are evaluated, not just up to the first hit: an operator
    reading the audit trail needs to see everything the brief tripped, and the
    reported verdict is the most severe of them.

    ``cleared_categories`` are the ones a human has looked at and released for
    this exact brief under this exact policy. They are dropped from the
    verdict, and named in ``cleared`` so the release is visible rather than
    silent. **A REJECT category is never clearable**: the policy file is where
    "we do not do this" is written, and a per-campaign exception to it would
    make the file advisory. Changing a REJECT means editing the YAML and
    bumping the version, which is a decision with a diff.
    """
    haystack, masked_tags = mask_forbidden_tags(text, forbidden_tags)
    releasable = frozenset(cleared_categories)

    matched_ids: list[str] = []
    matched_patterns: list[str] = []
    verdicts: list[Verdict] = []
    cleared: list[str] = []
    #: The rule named on the row is the one that drove the verdict.
    driving_rule: str | None = None
    driving_rank = -1

    for category in policy.categories:
        pattern = category.match(haystack)
        if pattern is None:
            continue

        if category.id in releasable and category.verdict is not Verdict.REJECT:
            cleared.append(category.id)
            continue

        matched_ids.append(category.id)
        matched_patterns.append(pattern)
        verdicts.append(category.verdict)

        if category.verdict.rank > driving_rank:
            driving_rank = category.verdict.rank
            driving_rule = f"{category.id}:{pattern}"

    return DeterministicOutcome(
        verdict=Verdict.strictest(*verdicts),
        rule=driving_rule,
        categories=tuple(matched_ids),
        matches=tuple(matched_patterns),
        cleared=tuple(cleared),
        masked_tags=masked_tags,
    )
