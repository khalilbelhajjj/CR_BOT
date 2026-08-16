"""Brief parsing port (SPEC 16.2).

Turns a ``RawCampaign`` into a ``RulesSpec``. Backed by an LLM in practice,
which is why the result carries the model id and parser version: when the
policy or the model changes, CROS must be able to find every decision made
under the old one and re-derive it.

The parser is never allowed to invent a constraint it did not read. Anything it
could not map lands in ``unparsed_clauses`` and pushes the campaign toward
human review (SPEC 46).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from cros.core.domain.rules_spec import RulesSpec
from cros.core.ports.campaign_source import RawCampaign
from cros.core.ports.usage import ProviderCall


@dataclass(frozen=True, slots=True)
class ParseResult:
    rules: RulesSpec
    parser_version: str
    model_id: str | None
    #: SHA-256 of the brief this spec was derived from. Re-parsing is skipped
    #: when the hash is unchanged, which is what stops a campaign rediscovered
    #: thirty times from being billed thirty times (V7 correction #4/#8).
    content_hash: str


@runtime_checkable
class BriefParser(Protocol):
    @property
    def parser_version(self) -> str: ...

    def parse(self, campaign: RawCampaign) -> ProviderCall[ParseResult]:
        """Parse a brief into a RulesSpec.

        Raises:
            ProviderError: the model answered but the answer did not validate
                against the RulesSpec schema. Callers must route the campaign
                to REVIEW_REQUIRED - never to a default-permissive spec.
        """
        ...
