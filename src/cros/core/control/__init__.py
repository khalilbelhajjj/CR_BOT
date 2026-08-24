"""The control plane's domain vocabulary (SPEC 4, SPEC 23).

What a human may do to an entity, and what each of those choices means - either
as a state transition (:mod:`~cros.core.control.actions`) or as a question whose
answer is a value no keyboard can carry (:mod:`~cros.core.control.prompts`).
Pure data: no database, no Telegram, no HTTP.
"""

from cros.core.control.actions import (
    ACTION_SPECS,
    CAMPAIGN_ENTITY,
    CLIP_ENTITY,
    POST_ENTITY,
    ActionSpec,
    ControlAction,
    FollowUp,
    actions_for,
    spec_for,
)
from cros.core.control.prompts import (
    PROMPT_SPECS,
    PromptSpec,
    ReplyKind,
    parse_reply,
    prompt_for,
    prompts_for,
)

__all__ = [
    "ACTION_SPECS",
    "CAMPAIGN_ENTITY",
    "CLIP_ENTITY",
    "POST_ENTITY",
    "PROMPT_SPECS",
    "ActionSpec",
    "ControlAction",
    "FollowUp",
    "PromptSpec",
    "ReplyKind",
    "actions_for",
    "parse_reply",
    "prompt_for",
    "prompts_for",
    "spec_for",
]
