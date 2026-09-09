"""The control plane: the operator's commands and how they are presented.

``cros.core.control`` holds what an action *means*. This package holds what
happens when one is taken - the transactions, the queue, the rendering - and
sits behind whatever transport delivers it.
"""

from cros.control.dispatch import (
    BriefIntake,
    CeleryDispatcher,
    Dispatcher,
    EthicalReleaser,
    InlineDispatcher,
    MediaIntake,
    NullDispatcher,
    PostRecorder,
    RefusingScreenshotIntake,
    ScreenshotIntake,
    TaskBriefIntake,
    TaskEthicalReleaser,
    TaskMediaIntake,
    TaskPostRecorder,
    TaskScreenshotIntake,
)
from cros.control.service import (
    ControlPlane,
    PressOutcome,
    ReplyOutcome,
)
from cros.control.views import CampaignView, PostView, StatusView

# From the store rather than through ``service``: the gates are defined where
# they are counted, and passing the name through a second module would make
# ``cros.control`` look like its owner.
from cros.infrastructure.postgres.attention import AWAITING_HUMAN

__all__ = [
    "AWAITING_HUMAN",
    "BriefIntake",
    "CampaignView",
    "CeleryDispatcher",
    "ControlPlane",
    "Dispatcher",
    "EthicalReleaser",
    "InlineDispatcher",
    "MediaIntake",
    "NullDispatcher",
    "PostRecorder",
    "PostView",
    "PressOutcome",
    "RefusingScreenshotIntake",
    "ReplyOutcome",
    "ScreenshotIntake",
    "StatusView",
    "TaskBriefIntake",
    "TaskEthicalReleaser",
    "TaskMediaIntake",
    "TaskPostRecorder",
    "TaskScreenshotIntake",
]
