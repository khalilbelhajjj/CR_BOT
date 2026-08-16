"""Ports: the interfaces through which the domain reaches the outside world.

Every external service is replaceable (SPEC 37). The domain depends on these
Protocols and never on ``openai``, ``anthropic``, ``elevenlabs``, ``boto3`` or
any platform SDK (SPEC 23).

Two rules apply to every port in this package:

1. **Cost is part of the contract.** Any operation that spends money returns a
   :class:`~cros.core.ports.usage.Usage` so that SPEC 34 is enforced by types
   rather than by discipline.
2. **Capability is explicit.** A port that may not be able to do something
   declares it (``PublishMode.UNSUPPORTED``) instead of failing obscurely or,
   worse, improvising an unauthorised path (SPEC 6.1).
"""

from cros.core.ports.usage import Money, ProviderCall, Usage

__all__ = ["Money", "ProviderCall", "Usage"]
