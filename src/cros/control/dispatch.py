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

from cros.core.domain.events import Actor
from cros.core.errors import CrosError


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


@runtime_checkable
class ClipDecider(Protocol):
    """How a pressed clip button reaches the code that owns clip decisions."""

    def approve(self, clip_id: uuid.UUID, *, actor: Actor) -> None:
        """VIDEO_REVIEW_REQUIRED -> HUMAN_APPROVED."""
        ...

    def reject(self, clip_id: uuid.UUID, *, reason: str, actor: Actor) -> None:
        """VIDEO_REVIEW_REQUIRED -> HUMAN_REJECTED. Terminal (SPEC 25)."""
        ...


class TaskClipDecider:
    """The real one: ``clip_tasks``, which already owns both decisions.

    Deliberately a thin forward rather than two transitions written out here.
    ``approve_clip`` and ``reject_clip`` carry things a re-implementation would
    quietly drop: the state check, the refusal of an empty rejection reason,
    the audit event types, and the kill-switch asymmetry - approving is guarded
    because it advances a clip toward publication, rejecting is not because an
    operator who has just thrown the switch is the one person who should still
    be able to clear a queue. A second implementation of that would be a second
    thing to keep right.

    Imported inside the methods: ``clip_tasks`` pulls in the Celery app and the
    whole worker package, and the control plane is imported by the CLI too.
    """

    def approve(self, clip_id: uuid.UUID, *, actor: Actor) -> None:
        from cros.infrastructure.workers.clip_tasks import approve_clip_guarded

        approve_clip_guarded(clip_id, actor=actor)

    def reject(self, clip_id: uuid.UUID, *, reason: str, actor: Actor) -> None:
        from cros.infrastructure.workers.clip_tasks import reject_clip

        reject_clip(clip_id, reason=reason, actor=actor)


class RefusingClipDecider:
    """Decides nothing, and says so. The default, for the same reason
    :class:`NullDispatcher` is: a control plane assembled without this wiring
    should be inert rather than surprisingly able to approve video."""

    def approve(self, clip_id: uuid.UUID, *, actor: Actor) -> None:
        raise CrosError(
            "No clip decider is configured, so this button cannot be honoured",
            remediation="construct ControlPlane(clip_decider=TaskClipDecider())",
            entity_type="clip",
            entity_id=str(clip_id),
        )

    def reject(self, clip_id: uuid.UUID, *, reason: str, actor: Actor) -> None:
        self.approve(clip_id, actor=actor)
