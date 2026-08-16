"""Brief parsing: prose in, ``RulesSpec`` out (SPEC 16.2)."""

from cros.campaign.parsing.llm_parser import LLMBriefParser
from cros.campaign.parsing.prompt import PARSER_VERSION, SYSTEM_PROMPT, rules_schema

__all__ = ["PARSER_VERSION", "SYSTEM_PROMPT", "LLMBriefParser", "rules_schema"]
