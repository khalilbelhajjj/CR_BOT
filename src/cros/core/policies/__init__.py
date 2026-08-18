"""Versioned policy documents and their loaders (SPEC 5).

A policy lives in a YAML file rather than in Python because it is edited by
whoever runs the system, not only by whoever wrote it. Keeping it as data means
a category can be added without a deploy, and - more importantly - means every
decision can name the exact policy document it was taken under.
"""

from cros.core.policies.content_loader import (
    DEFAULT_CONTENT_POLICY_PATH,
    SIGNAL_CODES,
    Boundaries,
    ClipWindow,
    ContentPolicy,
    DensityBand,
    Selection,
    load_content_policy,
    reset_content_policy_cache,
)
from cros.core.policies.economic_loader import (
    DEFAULT_ECONOMIC_POLICY_PATH,
    Budgets,
    EconomicPolicy,
    RecipeLine,
    Thresholds,
    UnitPrice,
    load_economic_policy,
    reset_economic_policy_cache,
)
from cros.core.policies.loader import (
    DEFAULT_POLICY_PATH,
    EthicalPolicy,
    PolicyCategory,
    load_policy,
    reset_policy_cache,
)
from cros.core.policies.render_loader import (
    DEFAULT_RENDER_POLICY_PATH,
    CaptionBounds,
    EncodeSettings,
    OutputBounds,
    QCThresholds,
    RenderPolicy,
    load_render_policy,
    reset_render_policy_cache,
)

__all__ = [
    "DEFAULT_CONTENT_POLICY_PATH",
    "DEFAULT_ECONOMIC_POLICY_PATH",
    "DEFAULT_POLICY_PATH",
    "DEFAULT_RENDER_POLICY_PATH",
    "SIGNAL_CODES",
    "Boundaries",
    "Budgets",
    "CaptionBounds",
    "ClipWindow",
    "ContentPolicy",
    "DensityBand",
    "EconomicPolicy",
    "EncodeSettings",
    "EthicalPolicy",
    "OutputBounds",
    "PolicyCategory",
    "QCThresholds",
    "RecipeLine",
    "RenderPolicy",
    "Selection",
    "Thresholds",
    "UnitPrice",
    "load_content_policy",
    "load_economic_policy",
    "load_policy",
    "load_render_policy",
    "reset_content_policy_cache",
    "reset_economic_policy_cache",
    "reset_policy_cache",
    "reset_render_policy_cache",
]
