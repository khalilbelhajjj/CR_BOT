"""The EthicalGate: deterministic denylist first, model second (SPEC 5)."""

from cros.core.ethical.denylist import evaluate, screening_text
from cros.core.ethical.gate import EthicalGate
from cros.core.ethical.models import DeterministicOutcome, EthicalVerdict
from cros.core.ethical.prompt import VERDICT_SCHEMA

__all__ = [
    "VERDICT_SCHEMA",
    "DeterministicOutcome",
    "EthicalGate",
    "EthicalVerdict",
    "evaluate",
    "screening_text",
]
