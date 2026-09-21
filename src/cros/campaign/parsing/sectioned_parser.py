"""A ``BriefParser`` that asks one question at a time (SPEC 16.2).

Same port, same refusal contract and the same governing rule as
``llm_parser.py``: nothing is invented, and a spec that does not validate is a
``ProviderError`` rather than an empty ``RulesSpec``. What differs is the shape
of the request - :mod:`cros.campaign.parsing.sections` explains why, and the
measurement that forced it.

Three decisions in here are worth knowing before changing anything:

**A section that fails does not fail the brief.** Five calls read one page, and
one of them answering unusably is not the same event as the model being unable
to read the page. The section's fields stay absent - which downstream reads as
"the brief was silent", the conservative direction - and the failure is named in
``parser_warnings`` so the operator sees *which* question went unanswered
rather than a campaign that looks fully read. If **every** section fails,
that is the model being unable to read the page, and it raises.

**Payout is the section allowed to veto.** An unusable payout answer cannot be
softened into silence: silence there means "no rate stated", the campaign is
unquantified, and a human is asked to price a campaign whose page printed the
rate perfectly clearly. So a failed payout section raises like a failed parse.

**A transport failure is never one of these cases.** ``ProviderUnavailableError``
propagates out of the first section that hits it, untouched and with no spec
written, because a crashed model server says nothing at all about the brief -
the lesson of 2026-09-21, recorded in ``campaign_tasks.parse_campaign``.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from pydantic import ValidationError

from cros.campaign.parsing.sections import (
    SECTIONED_PARSER_VERSION,
    SECTIONS,
    Section,
)
from cros.core.domain.enums import CostCategory
from cros.core.domain.rules_spec import RulesSpec
from cros.core.errors import ProviderError
from cros.core.logging import get_logger
from cros.core.ports.brief_parser import ParseResult
from cros.core.ports.campaign_source import RawCampaign
from cros.core.ports.llm import LLMClient, LLMMessage, LLMRequest, LLMResponse
from cros.core.ports.usage import Money, ProviderCall, Usage
from cros.core.services.idempotency import content_hash

logger = get_logger(__name__)

PURPOSE = "brief_parsing"


class SectionedBriefParser:
    """Parses a brief with one focused, grammar-constrained call per topic."""

    def __init__(
        self,
        llm: LLMClient,
        *,
        parser_version: str = SECTIONED_PARSER_VERSION,
        sections: tuple[Section, ...] = SECTIONS,
    ) -> None:
        self._llm = llm
        self._parser_version = parser_version
        self._sections = sections

    @property
    def parser_version(self) -> str:
        return self._parser_version

    def parse(self, campaign: RawCampaign) -> ProviderCall[ParseResult]:
        """Parse one brief across ``len(sections)`` calls.

        Raises:
            ProviderError: the payout question could not be answered usably, or
                no question could. Either way the caller must not treat the
                result as a spec.
            ProviderUnavailableError: raised by the client and not caught here.
        """
        spec: dict[str, Any] = {}
        warnings: list[str] = []
        unread: list[str] = []
        usages: list[Usage] = []
        raw: dict[str, Any] = {}
        answered = 0

        for section in self._sections:
            call = self._llm.complete(self._request(campaign, section))
            usages.append(call.usage)
            raw[section.name] = call.raw
            try:
                answer = _answer_of(call.result, campaign, section)
            except ProviderError as exc:
                if section.name == "payout":
                    raise
                # Named, not swallowed. The operator's next question is always
                # "what does it not know about this campaign", and the section
                # name is the whole answer.
                warnings.append(f"The '{section.name}' question was not answered: {exc.message}")
                # **And recorded where it changes the routing.** A
                # ``parser_warnings`` entry is a note; ``requires_human_review``
                # does not read it, so a spec carrying only warnings goes
                # through the automatic pipeline with a whole topic missing -
                # found by a test, not in production, which is the only reason
                # it is not a story about a campaign accepted without its
                # content rules. ``unparsed_clauses`` is the field whose
                # documented meaning is "the brief is only partially
                # understood", and an unanswered question is exactly that.
                unread.append(f"[unread: {section.name}] this part of the page was not read")
                logger.warning(
                    "brief_parser.section_failed",
                    section=section.name,
                    external_id=campaign.external_id,
                    error=exc.message,
                )
                continue
            answered += 1
            section.merge(spec, answer, campaign.raw_brief)

        if answered == 0:
            raise ProviderError(
                "The model answered none of the brief's sections usably",
                external_id=campaign.external_id,
                sections=len(self._sections),
            )

        if campaign.advertiser and not spec.get("advertiser"):
            # The ingress knew this before any model did; a section that
            # declined to name the advertiser must not erase it.
            spec["advertiser"] = campaign.advertiser
        if warnings:
            # Appended, not assigned: a merge raises its own warnings - a rate
            # for a platform CROS cannot publish to, a platform the page named
            # twice - and overwriting them here would drop the more specific of
            # the two kinds.
            spec["parser_warnings"] = (*warnings, *(spec.get("parser_warnings") or ()))
        if unread:
            spec["unparsed_clauses"] = tuple(unread) + tuple(spec.get("unparsed_clauses") or ())

        rules = _validated(spec, campaign)
        logger.info(
            "brief_parser.parsed",
            source=campaign.source,
            external_id=campaign.external_id,
            strategy="sectioned",
            sections_answered=answered,
            sections_total=len(self._sections),
            unparsed_clauses=len(rules.unparsed_clauses),
            needs_review=rules.requires_human_review(),
        )
        return ProviderCall(
            result=ParseResult(
                rules=rules,
                parser_version=self._parser_version,
                model_id=_model_of(usages),
                content_hash=content_hash(campaign.raw_brief),
            ),
            usage=_combined(usages),
            raw=raw,
        )

    def _request(self, campaign: RawCampaign, section: Section) -> LLMRequest:
        return LLMRequest(
            messages=(
                LLMMessage("system", section.system_prompt()),
                LLMMessage("user", _page(campaign)),
            ),
            max_output_tokens=section.max_output_tokens,
            temperature=0.0,
            json_schema=section.schema,
            purpose=PURPOSE,
            metadata={
                "source": campaign.source,
                "external_id": campaign.external_id,
                "section": section.name,
            },
        )


def _page(campaign: RawCampaign) -> str:
    return "\n\n".join(
        [
            f"TITLE:\n{campaign.title}",
            f"ADVERTISER:\n{campaign.advertiser or '(not stated)'}",
            f"SOURCE URL:\n{campaign.url or '(not stated)'}",
            f"PAGE (verbatim):\n{campaign.raw_brief}",
        ]
    )


def _answer_of(response: LLMResponse, campaign: RawCampaign, section: Section) -> dict[str, Any]:
    if response.was_truncated:
        raise ProviderError(
            "The model's answer was cut off before it finished",
            external_id=campaign.external_id,
            section=section.name,
            finish_reason=response.finish_reason,
            hint="raise the section's max_output_tokens",
        )
    if isinstance(response.parsed, dict):
        return response.parsed
    try:
        decoded = json.loads(response.text)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ProviderError(
            "The model did not answer with a JSON object",
            external_id=campaign.external_id,
            section=section.name,
            excerpt=response.text[:200],
        ) from exc
    if not isinstance(decoded, dict):
        raise ProviderError(
            "The model did not answer with a JSON object",
            external_id=campaign.external_id,
            section=section.name,
            excerpt=response.text[:200],
        )
    return decoded


def _validated(spec: dict[str, Any], campaign: RawCampaign) -> RulesSpec:
    try:
        return RulesSpec.model_validate(spec)
    except ValidationError as exc:
        raise ProviderError(
            "The assembled answer does not validate against RulesSpec",
            external_id=campaign.external_id,
            errors=exc.errors(include_url=False)[:5],
        ) from exc


def _model_of(usages: list[Usage]) -> str | None:
    for usage in usages:
        if usage.model:
            return usage.model
    return None


def _combined(usages: list[Usage]) -> Usage:
    """One ``Usage`` for the whole parse, with the sections added up.

    A parse is one priced operation to everything downstream - the cost table,
    the runway, the dashboard - and it stays one whatever number of calls it
    took to perform. The section count rides in ``units`` so that a parse which
    grew from one call to five is visible as exactly that rather than as five
    unexplained parses.
    """
    if not usages:  # pragma: no cover - defensive; parse() cannot reach it
        return Usage.free("unknown", CostCategory.LLM)

    first = usages[0]
    total = Decimal("0")
    for usage in usages:
        total += usage.cost.amount
    units: dict[str, int | Decimal] = {"llm_calls": len(usages)}
    for usage in usages:
        for key, value in usage.units.items():
            units[key] = units.get(key, 0) + value
    latencies = [u.latency_ms for u in usages if u.latency_ms is not None]
    return Usage(
        provider=first.provider,
        category=first.category,
        cost=Money(amount=total, currency=first.cost.currency),
        is_estimate=any(u.is_estimate for u in usages),
        units=units,
        provider_request_id=first.provider_request_id,
        latency_ms=sum(latencies) if latencies else None,
        model=_model_of(usages),
    )
