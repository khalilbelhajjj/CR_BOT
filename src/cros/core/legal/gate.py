"""The LegalGate (V7 correction #3).

Not in the original specification. It exists because of one asymmetry: a
shadowban costs an account some reach for a while, and a copyright strike ends
it. The economics of the two are not comparable, so the check that prevents the
second cannot be folded into a risk score - it is a gate that blocks.

What it enforces is narrow and precise: **before republishing someone else's
material, CROS requires a written grant that says so.**

A brief that says "clip our podcast" is an instruction to clip. It is not
evidence that whoever wrote it holds the rights, nor that they are transferring
them. Those are different claims, and only the second one is a defence.

Only TYPE A (direct clip) and TYPE D (no modification) republish third-party
material; ``ContentType.requires_rights_grant`` is the single place that is
decided. Types that produce original work pass without a grant.
"""

from __future__ import annotations

from dataclasses import dataclass

from cros.core.domain.enums import ContentType, Verdict
from cros.core.domain.rules_spec import RightsGrant, RulesSpec


@dataclass(frozen=True, slots=True)
class ContentTypeFinding:
    """The gate's conclusion for one production type."""

    content_type: ContentType
    verdict: Verdict
    reason: str


@dataclass(frozen=True, slots=True)
class LegalVerdict:
    verdict: Verdict
    reason: str
    findings: tuple[ContentTypeFinding, ...] = ()
    #: Types that came out APPROVE - the ones production is allowed to use.
    cleared_types: tuple[ContentType, ...] = ()
    clause_excerpt: str | None = None

    @property
    def approved(self) -> bool:
        return self.verdict is Verdict.APPROVE

    def payload(self) -> dict[str, object]:
        """Shape written to the ``LEGAL_REVIEWED`` audit event."""
        return {
            "verdict": self.verdict.value,
            "cleared_types": [t.value for t in self.cleared_types],
            "findings": [
                {
                    "content_type": f.content_type.value,
                    "verdict": f.verdict.value,
                    "reason": f.reason,
                }
                for f in self.findings
            ],
        }


#: Length of the grant clause quoted into the audit event. The full text is
#: already stored on ``campaign_rules.rights_grant``; this is for readability.
_EXCERPT_CHARS = 240


class LegalGate:
    """Checks documented rights against the production types requested."""

    def review(
        self,
        rules: RulesSpec,
        content_types: tuple[ContentType, ...] | None = None,
    ) -> LegalVerdict:
        """Assess every requested content type.

        Args:
            rules: the parsed brief.
            content_types: the types production intends to use. Defaults to
                whatever the brief itself permits - and if the brief permits
                nothing explicitly, to the types that need no grant.

        The overall verdict is the most severe of the per-type findings, so one
        blocked type blocks the campaign for that type without silently
        clearing the others.
        """
        requested = content_types if content_types is not None else _default_types(rules)
        if not requested:
            return LegalVerdict(
                verdict=Verdict.REVIEW_REQUIRED,
                reason=(
                    "The brief permits no production type that CROS can execute. "
                    "A human must decide whether a type was missed in parsing."
                ),
            )

        findings = tuple(self._assess(rules, content_type) for content_type in requested)
        overall = Verdict.strictest(*(f.verdict for f in findings))
        cleared = tuple(f.content_type for f in findings if f.verdict is Verdict.APPROVE)

        return LegalVerdict(
            verdict=overall,
            reason=_summarise(overall, findings),
            findings=findings,
            cleared_types=cleared,
            clause_excerpt=_excerpt(rules.rights_grant),
        )

    def _assess(self, rules: RulesSpec, content_type: ContentType) -> ContentTypeFinding:
        if not rules.permits_content_type(content_type):
            return ContentTypeFinding(
                content_type,
                Verdict.REJECT,
                "The brief does not permit this production type.",
            )

        if not content_type.requires_rights_grant:
            return ContentTypeFinding(
                content_type,
                Verdict.APPROVE,
                "Original work; no third-party rights grant needed.",
            )

        grant = rules.rights_grant
        if grant is None:
            return ContentTypeFinding(
                content_type,
                Verdict.REJECT,
                (
                    "Republishing third-party material with no documented rights grant. "
                    "A brief inviting clipping is an instruction, not a licence."
                ),
            )

        if not grant.clause_text.strip():
            return ContentTypeFinding(
                content_type,
                Verdict.REJECT,
                "A rights grant is recorded but carries no clause text to rely on.",
            )

        if content_type in grant.covers_content_types:
            return ContentTypeFinding(
                content_type,
                Verdict.APPROVE,
                "A rights grant explicitly covering this production type is on file.",
            )

        if not grant.covers_content_types:
            # Not a rejection: a real clause often grants broad usage without
            # enumerating CROS's internal type taxonomy. It is also not an
            # approval, because "broad" is a reading, and a human should be the
            # one who makes it.
            return ContentTypeFinding(
                content_type,
                Verdict.REVIEW_REQUIRED,
                (
                    "A rights grant is on file but does not say which production types "
                    "it covers. A human must confirm it extends to this one."
                ),
            )

        covered = ", ".join(sorted(t.value for t in grant.covers_content_types))
        return ContentTypeFinding(
            content_type,
            Verdict.REJECT,
            f"The rights grant covers {covered} and does not extend to this type.",
        )


def _default_types(rules: RulesSpec) -> tuple[ContentType, ...]:
    """The production types to assess when the caller names none."""
    if rules.content.allowed_content_types:
        return rules.content.allowed_content_types
    return tuple(t for t in ContentType if rules.permits_content_type(t))


def _summarise(overall: Verdict, findings: tuple[ContentTypeFinding, ...]) -> str:
    driving = [f for f in findings if f.verdict is overall]
    if overall is Verdict.APPROVE:
        cleared = ", ".join(f.content_type.value for f in driving)
        return f"Rights cleared for: {cleared}."
    head = driving[0]
    suffix = f" (and {len(driving) - 1} other type(s))" if len(driving) > 1 else ""
    return f"{head.content_type.value}: {head.reason}{suffix}"


def _excerpt(grant: RightsGrant | None) -> str | None:
    if grant is None:
        return None
    text = " ".join(grant.clause_text.split())
    return text if len(text) <= _EXCERPT_CHARS else f"{text[:_EXCERPT_CHARS]}..."


legal_gate = LegalGate()
