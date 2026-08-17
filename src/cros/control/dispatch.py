"""Asking for the pipeline to carry on (SPEC 16).

A button that puts a campaign back into the pipeline has to be followed by
something that runs it. There are exactly three sensible answers to "what", and
this module names all three rather than picking one silently:

:class:`CeleryDispatcher`   hand it to the worker. The default in production:
                            the control plane stays responsive, and a step that
                            calls an LLM does not run inside a poll loop.
:class:`InlineDispatcher`   run it here and now. Useful with no broker - a
                            laptop, a test - and honest about the cost: the
                            press blocks until the walk finishes.
:class:`NullDispatcher`     do nothing, and say so. The default in the
                            constructor, because a control plane built without
                            a dispatcher should be inert rather than
                            surprisingly autonomous.

Each returns a sentence for the operator. "Queued for the worker" and "ran to
RECOMMENDED" are different promises and should not read the same.
"""

from __future__ import annotations

import uuid
from typing import Protocol, runtime_checkable


@runtime_checkable
class Dispatcher(Protocol):
    def advance(self, campaign_id: uuid.UUID) -> str:
        """Carry the campaign on from its current state. Returns what happened."""
        ...


class NullDispatcher:
    """Moves nothing. The campaign sits where the action left it."""

    def advance(self, campaign_id: uuid.UUID) -> str:
        return "not queued: no dispatcher is configured"


class InlineDispatcher:
    """Runs the pipeline in the calling process, to completion."""

    def advance(self, campaign_id: uuid.UUID) -> str:
        from cros.infrastructure.workers.pipeline import advance as run

        walk = run(campaign_id)
        return f"ran: {walk.summary()}"


class CeleryDispatcher:
    """Hands the walk to a worker.

    Failure to enqueue is not swallowed here. The caller has already committed
    a transition, so it needs to know the difference between "the worker has
    it" and "nothing is going to happen" - and it is the caller that owns
    telling the operator which.
    """

    def advance(self, campaign_id: uuid.UUID) -> str:
        from cros.infrastructure.workers.pipeline import advance_campaign_task

        advance_campaign_task.delay(str(campaign_id))
        return "queued for the worker"
