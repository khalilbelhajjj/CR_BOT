"""Brief parsing: prose in, ``RulesSpec`` out (SPEC 16.2)."""

from cros.campaign.parsing.llm_parser import LLMBriefParser
from cros.campaign.parsing.prompt import PARSER_VERSION, SYSTEM_PROMPT, rules_schema
from cros.campaign.parsing.rule_parser import RuleBriefParser
from cros.campaign.parsing.sectioned_parser import SectionedBriefParser
from cros.campaign.parsing.sections import SECTIONED_PARSER_VERSION, SECTIONS

__all__ = [
    "PARSER_VERSION",
    "SECTIONED_PARSER_VERSION",
    "SECTIONS",
    "SYSTEM_PROMPT",
    "LLMBriefParser",
    "RuleBriefParser",
    "SectionedBriefParser",
    "rules_schema",
]
