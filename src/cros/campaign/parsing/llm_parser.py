"""LLM-backed brief parser (SPEC 16.2).

Implements the ``BriefParser`` port against any ``LLMClient``. It contains no
vendor knowledge: swapping providers changes which client is injected, not this
file.

The failure contract is the interesting part and it is set by the port: a model
answer that does not validate raises ``ProviderError``. It does not fall back to
an empty ``RulesSpec``. An empty spec is not a neutral default - downstream it
reads as "the brief imposed no constraints", which is the most permissive
possible reading of a brief nobody managed to read.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from cros.campaign.parsing.prompt import (
    PARSER_VERSION,
    SYSTEM_PROMPT,
    render_user_prompt,
    rules_schema,
)
from cros.core.domain.rules_spec import RulesSpec
from cros.core.errors import ProviderError
from cros.core.logging import get_logger
from cros.core.ports.brief_parser import ParseResult
from cros.core.ports.campaign_source import RawCampaign
from cros.core.ports.llm import LLMClient, LLMMessage, LLMRequest, LLMResponse
from cros.core.ports.usage import ProviderCall
from cros.core.services.idempotency import content_hash

logger = get_logger(__name__)

PURPOSE = "brief_parsing"


class LLMBriefParser:
    """Parses briefs with a language model under a fixed schema."""

    def __init__(
        self,
        llm: LLMClient,
        *,
        parser_version: str = PARSER_VERSION,
        max_output_tokens: int = 4096,
    ) -> None:
        self._llm = llm
        self._parser_version = parser_version
        self._max_output_tokens = max_output_tokens

    @property
    def parser_version(self) -> str:
        return self._parser_version

    def parse(self, campaign: RawCampaign) -> ProviderCall[ParseResult]:
        """Parse one brief.

        Raises:
            ProviderError: the model answered but the answer is unusable. The
                caller routes the campaign to REVIEW_REQUIRED.
            ProviderUnavailableError: the provider could not be reached. Raised
                by the client and deliberately not caught here - a transport
                failure is retryable, an invalid answer is not, and collapsing
                the two would retry something that will never succeed.
        """
        request = LLMRequest(
            messages=(
                LLMMessage("system", SYSTEM_PROMPT),
                LLMMessage(
                    "user",
                    render_user_prompt(
                        title=campaign.title,
                        raw_brief=campaign.raw_brief,
                        advertiser=campaign.advertiser,
                        url=campaign.url,
                    ),
                ),
            ),
            max_output_tokens=self._max_output_tokens,
            temperature=0.0,
            json_schema=rules_schema(),
            purpose=PURPOSE,
            metadata={"source": campaign.source, "external_id": campaign.external_id},
        )

        call = self._llm.complete(request)
        rules = self._rules_from(call.result, campaign)

        logger.info(
            "brief_parser.parsed",
            source=campaign.source,
            external_id=campaign.external_id,
            unparsed_clauses=len(rules.unparsed_clauses),
            needs_review=rules.requires_human_review(),
        )

        return ProviderCall(
            result=ParseResult(
                rules=rules,
                parser_version=self._parser_version,
                model_id=call.result.model,
                content_hash=content_hash(campaign.raw_brief),
            ),
            usage=call.usage,
            raw=call.raw,
        )

    def _rules_from(self, response: LLMResponse, campaign: RawCampaign) -> RulesSpec:
        if response.was_truncated:
            raise ProviderError(
                "The model's brief parse was cut off before it finished",
                external_id=campaign.external_id,
                finish_reason=response.finish_reason,
                hint="raise max_output_tokens or shorten the brief",
            )

        payload = _payload_of(response)
        if payload is None:
            raise ProviderError(
                "The model did not answer with a JSON object",
                external_id=campaign.external_id,
                excerpt=response.text[:200],
            )

        try:
            return RulesSpec.model_validate(_converted_rates(payload))
        except ValidationError as exc:
            raise ProviderError(
                "The model's answer does not validate against RulesSpec",
                external_id=campaign.external_id,
                errors=exc.errors(include_url=False)[:5],
            ) from exc


def _converted_rates(payload: dict[str, Any]) -> dict[str, Any]:
    """Divide the quoted rates into rates per thousand views, before validating.

    The other half of the fix in :func:`~cros.campaign.parsing.sections.
    per_thousand`, on the monolithic path. This prompt asks for the same two
    printed facts - the amount and the views it is printed against - so the
    arithmetic has to happen on this path too, or a hosted model's "80 per 100k"
    would validate as 80 per thousand.

    A rate that cannot be converted is **removed** rather than passed through at
    face value: an absent rate is an unquantified payout, which parks the
    campaign for a human, and a wrong one is a card that reads a hundred times
    the truth.
    """
    from cros.campaign.parsing.sections import per_thousand

    payout = payload.get("payout")
    if not isinstance(payout, dict):
        return payload

    payout = dict(payout)
    if payout.get("rate") is not None:
        converted = per_thousand(payout["rate"], payout.get("rate_basis_views"))
        if converted is None:
            payout.pop("rate", None)
            payout.pop("rate_basis_views", None)
        else:
            payout["rate"], payout["rate_basis_views"] = converted

    rates = payout.get("platform_rates")
    if isinstance(rates, list):
        kept: list[Any] = []
        for entry in rates:
            if not isinstance(entry, dict):
                continue
            converted = per_thousand(entry.get("rate"), entry.get("rate_basis_views"))
            if converted is None:
                continue
            entry = dict(entry)
            entry["rate"], entry["rate_basis_views"] = converted
            kept.append(entry)
        payout["platform_rates"] = kept

    return {**payload, "payout": payout}


def _payload_of(response: LLMResponse) -> dict[str, Any] | None:
    if isinstance(response.parsed, dict):
        return response.parsed
    try:
        decoded = json.loads(response.text)
    except (json.JSONDecodeError, TypeError):
        return None
    return decoded if isinstance(decoded, dict) else None
