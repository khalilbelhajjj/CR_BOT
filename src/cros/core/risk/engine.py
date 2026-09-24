"""The RiskGate (SPEC 7).

Deterministic and pure. Given a parsed brief and the execution context, it
enumerates every factor that applies and takes the worst one as the level.

Two consequences of "take the maximum" worth stating, because both are relied
on by tests:

* adding a factor can never lower the level, so a more thorough assessment is
  never a more optimistic one;
* ``BLOCKED`` is not a severity, it is a claim that no lawful execution path
  exists. It is emitted only when that is literally true - no authorised
  publishing mode, or republication with no rights at all.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from cros.core.domain.enums import (
    ConfidenceLevel,
    ContentType,
    PublishMode,
    RiskLevel,
)
from cros.core.domain.platforms import permits_platform
from cros.core.domain.rules_spec import ModificationPolicy, RulesSpec
from cros.core.risk.models import RiskAssessment, RiskFactor, acknowledgeable


@dataclass(frozen=True, slots=True)
class RiskContext:
    """Execution facts the brief itself cannot supply.

    Every field is per campaign except ``publish_mode``, which is a property of
    the running process - which publisher adapters are wired - and is declared
    once at start-up. The rest are read from the accounts table for the campaign
    being assessed; a default left in place for all of them is how two real
    factors went unraisable for as long as they did.
    """

    #: The best publishing path actually available for the target platforms.
    publish_mode: PublishMode = PublishMode.UNSUPPORTED
    #: Where this campaign would actually be posted. Not "every channel that
    #: exists": see :func:`resolve_targets`, which decides it, and why a wrong
    #: answer here is worse than the empty one it replaced.
    target_platforms: tuple[str, ...] = ()
    #: Past posts under comparable conditions. Drives confidence, nothing else -
    #: it must never be used to talk a level down.
    observation_count: int = 0
    #: Accounts currently in QUARANTINE on the target platforms.
    quarantined_accounts: int = 0


def resolve_targets(available: tuple[str, ...], allowed: tuple[str, ...]) -> tuple[str, ...]:
    """Which platforms this campaign would actually be posted on.

    Pure, and separate from :func:`assess`, because it is the one part of the
    risk context that has to be *decided* rather than read. Nothing in CROS
    allocates an account to a campaign, so "the target platforms" is not a fact
    anybody has written down; it is an inference from what channels exist and
    what the brief permits, and inferring it wrongly is how a gate raises a
    factor about something that was never going to happen.

    Three cases, and the middle one is the reason this is not a one-line
    intersection:

    * **The brief names no platforms.** Everything available is a target. The
      execution factor skips an empty ``allowed`` anyway, so this only ever
      feeds the quarantine count.
    * **Some available platform is permitted.** Only the permitted ones are
      targets. Passing the rest would raise ``platform_not_permitted`` HIGH
      because the operator happens to *also* own a YouTube channel, on a
      TikTok-only brief that will be posted to TikTok - a wrong verdict where
      the old constant produced only silence, which is a bad trade.
    * **None is permitted.** The available ones are returned, so the factor
      fires and names them. This is the case the whole thing exists for: a
      brief that permits only platforms nobody has a channel on is a campaign
      that cannot be served, and it should say so before the operator spends a
      render on it.
    """
    if not allowed:
        return available
    permitted = tuple(platform for platform in available if permits_platform(allowed, platform))
    return permitted or available


def assess(
    rules: RulesSpec,
    content_types: tuple[ContentType, ...] = (),
    context: RiskContext | None = None,
    acknowledged: Sequence[str] = (),
) -> RiskAssessment:
    """Score one campaign. Pure: same inputs, same assessment, always.

    ``acknowledged`` names risk factors a human has read and released for this
    brief. An acknowledged factor is **still reported** - it is dropped from
    the level, never from the assessment - because the whole value of the list
    is that somebody can look at it afterwards and see what was accepted and by
    what argument. A factor that vanished when accepted would make an accepted
    risk indistinguishable from one that never fired.

    Only :data:`~cros.core.risk.models.ACKNOWLEDGEABLE_FACTORS` may be released,
    and the filter is here rather than at the call site so that no caller can
    widen it.
    """
    ctx = context or RiskContext()
    factors: list[RiskFactor] = []

    factors.extend(_rights_factors(rules, content_types))
    factors.extend(_comprehension_factors(rules))
    factors.extend(_compliance_factors(rules))
    factors.extend(_execution_factors(rules, ctx))

    released = {code for code in acknowledged if acknowledgeable(code)}
    counting = [factor for factor in factors if factor.code not in released]
    level = max((f.level for f in counting), key=lambda lvl: lvl.rank, default=RiskLevel.LOW)

    return RiskAssessment(
        level=level,
        factors=tuple(factors),
        acknowledged=tuple(sorted(released)),
        confidence=ConfidenceLevel.from_sample_size(ctx.observation_count),
        observation_count=ctx.observation_count,
    )


# --- factor groups ----------------------------------------------------------


def _rights_factors(rules: RulesSpec, content_types: tuple[ContentType, ...]) -> list[RiskFactor]:
    republishing = tuple(t for t in content_types if t.requires_rights_grant)
    if not republishing:
        return []

    grant = rules.rights_grant
    names = ", ".join(t.value for t in republishing)

    if grant is None:
        return [
            RiskFactor(
                code="rights_absent",
                label="Republication with no rights grant",
                level=RiskLevel.BLOCKED,
                detail=(
                    f"{names} republish third-party material and no grant is on file. "
                    "A copyright strike is permanent; no expected value offsets it."
                ),
            )
        ]

    uncovered = tuple(t for t in republishing if t not in grant.covers_content_types)
    if uncovered and not grant.covers_content_types:
        return [
            RiskFactor(
                code="rights_unscoped",
                label="Rights grant does not name the production types",
                level=RiskLevel.HIGH,
                detail=(
                    "A clause is on file but does not enumerate what it covers, "
                    f"including {', '.join(t.value for t in uncovered)}."
                ),
            )
        ]
    if uncovered:
        return [
            RiskFactor(
                code="rights_partial",
                label="Rights grant does not extend to every type requested",
                level=RiskLevel.HIGH,
                detail=f"Not covered: {', '.join(t.value for t in uncovered)}.",
            )
        ]

    if grant.source_url is None and grant.evidence_key is None:
        return [
            RiskFactor(
                code="rights_unevidenced",
                label="Rights grant has no source or screenshot",
                level=RiskLevel.MEDIUM,
                detail=(
                    "The clause was recorded without a link or capture. It cannot be "
                    "re-verified if the advertiser later edits the brief."
                ),
            )
        ]
    return []


def _comprehension_factors(rules: RulesSpec) -> list[RiskFactor]:
    """How much of the brief CROS actually understood."""
    factors: list[RiskFactor] = []

    if rules.unparsed_clauses:
        # Not "wasn't understood" - every field the schema has a slot for
        # (rate, platforms, pool, minimum views...) was extracted; this is
        # what is left over. Almost every real brief leaves something over -
        # a bio link, an overlay, a pinned comment - so wording this as a
        # comprehension failure made HIGH read as "the parser is broken" on
        # nearly every campaign, when the honest sentence is "count these
        # sentences before you release."
        factors.append(
            RiskFactor(
                code="unparsed_clauses",
                label="The brief has clauses outside the standard terms",
                level=RiskLevel.HIGH,
                detail=(
                    f"{len(rules.unparsed_clauses)} clause(s) do not map onto the rules "
                    "schema - not a parsing failure, just terms no generic schema holds "
                    "a field for. An unread one is still an unmet obligation."
                ),
            )
        )
    elif rules.parser_warnings:
        factors.append(
            RiskFactor(
                code="parser_warnings",
                label="The parser was unsure about part of the brief",
                level=RiskLevel.MEDIUM,
                detail="; ".join(rules.parser_warnings[:3]),
            )
        )

    if not rules.payout.is_quantified:
        factors.append(
            RiskFactor(
                code="payout_unquantified",
                label="Payout terms are not quantified",
                level=RiskLevel.MEDIUM,
                detail=(
                    "No rate or no payout model, so effort cannot be priced. "
                    "The economic engine will refuse to score this rather than guess."
                ),
            )
        )

    if rules.content.modification_policy is ModificationPolicy.UNKNOWN:
        factors.append(
            RiskFactor(
                code="modification_policy_unknown",
                label="The brief does not say what may be edited",
                level=RiskLevel.MEDIUM,
                detail="Absence of a stated policy is not permission to edit.",
            )
        )

    return factors


def _compliance_factors(rules: RulesSpec) -> list[RiskFactor]:
    """Obligations that fall on the publisher regardless of the brief."""
    factors: list[RiskFactor] = []

    if rules.content.required_disclosure is None:
        factors.append(
            RiskFactor(
                code="disclosure_unspecified",
                label="The brief mandates no paid-partnership disclosure",
                level=RiskLevel.MEDIUM,
                detail=(
                    "Paid promotion generally requires disclosure whether or not the "
                    "advertiser asks for it. The obligation is the publisher's."
                ),
            )
        )

    if rules.content.forbidden_content:
        factors.append(
            RiskFactor(
                code="forbidden_content_clauses",
                label="The brief forbids specific content",
                level=RiskLevel.LOW,
                detail=(
                    f"{len(rules.content.forbidden_content)} restriction(s) that "
                    "generated clips must be checked against before publication."
                ),
            )
        )

    if rules.publication.requires_original_account:
        factors.append(
            RiskFactor(
                code="original_account_required",
                label="Only an original account may post",
                level=RiskLevel.MEDIUM,
                detail="Multi-account distribution is not available for this campaign.",
            )
        )

    return factors


def _execution_factors(rules: RulesSpec, ctx: RiskContext) -> list[RiskFactor]:
    """Whether an authorised path to publish exists at all (SPEC 6.1)."""
    factors: list[RiskFactor] = []

    if ctx.publish_mode is PublishMode.UNSUPPORTED:
        factors.append(
            RiskFactor(
                code="publish_mode_unsupported",
                label="No authorised publishing path",
                level=RiskLevel.BLOCKED,
                detail=(
                    "No official API or authorised integration is available for the "
                    "target platforms, and CROS does not improvise one."
                ),
            )
        )
    elif ctx.publish_mode is PublishMode.ASSISTED:
        factors.append(
            RiskFactor(
                code="publish_mode_assisted",
                label="Publication requires a human step",
                level=RiskLevel.LOW,
                detail="Every post has to be completed manually by the operator.",
            )
        )

    allowed = rules.publication.allowed_platforms
    if allowed and ctx.target_platforms:
        # Through the vocabulary, not literally. A brief saying "YouTube
        # Shorts" and a channel recorded as "youtube" are the same platform,
        # and comparing the strings raised HIGH on the one campaign the
        # operator could actually serve.
        outside = tuple(p for p in ctx.target_platforms if not permits_platform(allowed, p))
        if outside:
            factors.append(
                RiskFactor(
                    code="platform_not_permitted",
                    label="Target platform is outside the brief",
                    level=RiskLevel.HIGH,
                    detail=(
                        f"{', '.join(outside)} not in the permitted set "
                        f"({', '.join(allowed)}). Posts there would not be payable "
                        "and may breach the brief."
                    ),
                )
            )

    if ctx.quarantined_accounts:
        factors.append(
            RiskFactor(
                code="accounts_quarantined",
                label="Accounts on the target platforms are quarantined",
                level=RiskLevel.MEDIUM,
                detail=(
                    f"{ctx.quarantined_accounts} account(s) already under restriction, "
                    "which is evidence the platform is currently acting on this niche."
                ),
            )
        )

    return factors
