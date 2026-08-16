"""The EconomicEngine: cost, break-even, capacity, and what is not knowable yet.

Break-even is arithmetic. Expected value is a forecast, and CROS has no post
history to forecast from - so this package computes the first, reports the
second as UNKNOWN, and never lets one look like the other (SPEC 18, SPEC 46).
"""

from cros.core.economics.engine import AccountCapacity, ScoreContext, best_of, score
from cros.core.economics.models import CampaignScore, ScoreFactor, ScoreImpact
from cros.core.economics.ranking import rank, rank_key

__all__ = [
    "AccountCapacity",
    "CampaignScore",
    "ScoreContext",
    "ScoreFactor",
    "ScoreImpact",
    "best_of",
    "rank",
    "rank_key",
    "score",
]
