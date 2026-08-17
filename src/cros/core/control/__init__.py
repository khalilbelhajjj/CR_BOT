"""The control plane's domain vocabulary (SPEC 4, SPEC 23).

What a human may do to an entity, and what each of those choices means as a
state transition. Pure data: no database, no Telegram, no HTTP.
"""

from cros.core.control.actions import (
    ACTION_SPECS,
    ActionSpec,
    ControlAction,
    FollowUp,
    actions_for,
    spec_for,
)

__all__ = [
    "ACTION_SPECS",
    "ActionSpec",
    "ControlAction",
    "FollowUp",
    "actions_for",
    "spec_for",
]
