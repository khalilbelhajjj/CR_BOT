"""The control plane: the operator's commands and how they are presented.

``cros.core.control`` holds what an action *means*. This package holds what
happens when one is taken - the transactions, the queue, the rendering - and
sits behind whatever transport delivers it.
"""

from cros.control.dispatch import (
    CeleryDispatcher,
    Dispatcher,
    InlineDispatcher,
    NullDispatcher,
)
from cros.control.service import AWAITING_HUMAN, ControlPlane, PressOutcome
from cros.control.views import CampaignView, StatusView

__all__ = [
    "AWAITING_HUMAN",
    "CampaignView",
    "CeleryDispatcher",
    "ControlPlane",
    "Dispatcher",
    "InlineDispatcher",
    "NullDispatcher",
    "PressOutcome",
    "StatusView",
]
