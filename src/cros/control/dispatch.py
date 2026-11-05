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
from typing import Any, NoReturn, Protocol, runtime_checkable

from cros.core.domain.events import Actor
from cros.core.errors import CrosError
from cros.core.ports.llm import LLMImage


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
class MediaIntake(Protocol):
    """How a video the operator sent reaches the code that stores it."""

    def submit(
        self,
        data: bytes,
        *,
        media_type: str,
        note: str,
        campaign_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Store the media and return ``{asset_id, state, advanced}``."""
        ...


class TaskMediaIntake:
    """The real one: ``asset_tasks``, run **in this process**.

    Not dispatched to a worker, and that is the load-bearing detail. The bytes
    arrive here, and the only way to hand a worker a file is a path both
    processes can see - which, in the container stack, they cannot: the control
    plane and the worker are separate containers with separate filesystems. A
    temp file written here and named in a Celery message would be a path the
    worker resolves to nothing.

    So the download lands in a temp file, ``ingest_asset`` reads it into the
    object store, and the temp file goes away. What happens *after* storage -
    transcription, moment detection - is dispatched normally, because by then
    the material is somewhere both processes can reach.
    """

    def submit(
        self,
        data: bytes,
        *,
        media_type: str,
        note: str,
        campaign_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        import tempfile
        from pathlib import Path

        from cros.infrastructure.workers.asset_tasks import ingest_asset, register_asset

        asset_id = register_asset(media_type=media_type, campaign_id=campaign_id, note=note)

        with tempfile.TemporaryDirectory(prefix="cros-upload-") as folder:
            path = Path(folder) / "upload.bin"
            path.write_bytes(data)
            result = ingest_asset(asset_id, local_path=path)

        return {"asset_id": str(asset_id), **result}


class RefusingMediaIntake:
    """Stores nothing, and says so - the default, for the same reason
    :class:`RefusingClipDecider` is."""

    def submit(
        self,
        data: bytes,
        *,
        media_type: str,
        note: str,
        campaign_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        raise CrosError(
            "No media intake is configured, so this video cannot be stored",
            remediation="construct ControlPlane(media_intake=TaskMediaIntake())",
        )


@runtime_checkable
class BriefIntake(Protocol):
    """How a brief an operator hands over reaches the code that ingests it."""

    def submit(self, raw_brief: str, *, actor: Actor) -> dict[str, Any]:
        """Create the campaign. Returns ``{campaign_id, created}``."""
        ...


class TaskBriefIntake:
    """The real one: ``campaign_tasks.submit_brief``.

    Imported inside the method, exactly as :class:`TaskClipDecider` does it.
    """

    def submit(self, raw_brief: str, *, actor: Actor) -> dict[str, Any]:
        from cros.infrastructure.workers.campaign_tasks import submit_brief

        return submit_brief(raw_brief, actor=actor)


class RefusingBriefIntake:
    """Accepts nothing, and says so - the default, for the same reason
    :class:`RefusingClipDecider` is."""

    def submit(self, raw_brief: str, *, actor: Actor) -> dict[str, Any]:
        raise CrosError(
            "No brief intake is configured, so this brief cannot be accepted",
            remediation="construct ControlPlane(brief_intake=TaskBriefIntake())",
        )


@runtime_checkable
class ScreenshotIntake(Protocol):
    """How screenshots of a campaign page reach the code that reads them."""

    def submit(
        self, images: tuple[LLMImage, ...], *, actor: Actor, note: str = ""
    ) -> dict[str, Any]:
        """Transcribe and ingest. Returns ``{campaign_id, transcription, ...}``.

        ``campaign_id`` is ``None`` with ``is_campaign`` false when the picture
        turned out not to be a campaign page - a normal outcome, not an error.
        """
        ...


class TaskScreenshotIntake:
    """The real one: ``campaign_tasks.submit_screenshot``."""

    def submit(
        self, images: tuple[LLMImage, ...], *, actor: Actor, note: str = ""
    ) -> dict[str, Any]:
        from cros.infrastructure.workers.campaign_tasks import submit_screenshot

        return submit_screenshot(images, actor=actor, note=note)


class RefusingScreenshotIntake:
    """Accepts nothing, and says so.

    Worth its own refusal rather than sharing the brief intake's: a control
    plane can perfectly well be wired for pasted briefs and not for screenshots
    - reading one needs a vision model, which is a separate thing to have
    configured - and an operator whose photo does nothing deserves to be told
    which half is missing.
    """

    def submit(
        self, images: tuple[LLMImage, ...], *, actor: Actor, note: str = ""
    ) -> dict[str, Any]:
        raise CrosError(
            "No screenshot reader is configured, so this picture cannot be read",
            remediation="construct ControlPlane(screenshot_intake=TaskScreenshotIntake())",
        )


@runtime_checkable
class EthicalReleaser(Protocol):
    """How a card asks about, and grants, the release of an ethical finding.

    A protocol for the reason :class:`ClipDecider` is one: the rule about what
    may be released - deterministic findings only, never a ``REJECT``, never
    the model's own reading - belongs to the gate's own module, and a second
    copy of it here would be a second thing to keep right.
    """

    def releasable(self, campaign_id: uuid.UUID) -> tuple[str, ...]:
        """The findings a human could release, empty when there are none."""
        ...

    def clear(self, campaign_id: uuid.UUID, *, reason: str, actor: Actor) -> dict[str, Any]:
        """REVIEW_REQUIRED -> ETHICAL_REVIEW, recording what was released."""
        ...


class TaskEthicalReleaser:
    """The real one: ``campaign_tasks``, which owns the gate.

    Imported inside the methods, exactly as :class:`TaskClipDecider` does it.
    """

    def releasable(self, campaign_id: uuid.UUID) -> tuple[str, ...]:
        from cros.infrastructure.postgres.session import session_scope
        from cros.infrastructure.workers.campaign_tasks import _require_gate, clearable_findings

        with session_scope() as session:
            return clearable_findings(session, campaign_id, policy=_require_gate().policy)

    def clear(self, campaign_id: uuid.UUID, *, reason: str, actor: Actor) -> dict[str, Any]:
        from cros.infrastructure.workers.campaign_tasks import clear_findings

        return clear_findings(campaign_id, reason=reason, actor=actor)


class RefusingEthicalReleaser:
    """Releases nothing, and offers nothing.

    ``releasable`` returning empty is what keeps the default inert: a control
    plane assembled without this wiring draws no clearance button at all,
    rather than drawing one that raises when pressed.
    """

    def releasable(self, campaign_id: uuid.UUID) -> tuple[str, ...]:
        return ()

    def clear(self, campaign_id: uuid.UUID, *, reason: str, actor: Actor) -> dict[str, Any]:
        raise CrosError(
            "No ethical releaser is configured, so this clearance cannot be honoured",
            remediation="construct ControlPlane(ethical_releaser=TaskEthicalReleaser())",
            entity_type="campaign",
            entity_id=str(campaign_id),
        )


@runtime_checkable
class ProductionStarter(Protocol):
    """How an Approve reaches the code that turns a campaign into clips.

    Two moments, because an Approve arrives in two shapes. On a recommended
    card it is the decision and production starts. On a parked card the gates
    run again first, so the approval is *noted* and honoured where they finish
    - asking the operator a second time is the loop they reported on
    2026-11-05 as "il prend pas l'action".
    """

    def note_approval(self, campaign_id: uuid.UUID, *, actor: Actor) -> None:
        """Carry the operator's approval to where the gates finish."""
        ...

    def start(self, campaign_id: uuid.UUID) -> str:
        """Queue download, cut and render of the campaign's footage."""
        ...


class NullProductionStarter:
    """Notes nothing and starts nothing; an approval stops at the manual join."""

    def note_approval(self, campaign_id: uuid.UUID, *, actor: Actor) -> None:
        return None

    def start(self, campaign_id: uuid.UUID) -> str:
        return "not queued: no production is configured"


class TaskProductionStarter:
    """The real one: ``production_tasks``, with the work handed to the worker."""

    def note_approval(self, campaign_id: uuid.UUID, *, actor: Actor) -> None:
        from cros.infrastructure.workers.production_tasks import record_operator_approval

        record_operator_approval(campaign_id, actor=actor)

    def start(self, campaign_id: uuid.UUID) -> str:
        from cros.infrastructure.workers.celery_app import celery_app

        celery_app.send_task("cros.critical.produce_campaign", args=[str(campaign_id)])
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


@runtime_checkable
class PostRecorder(Protocol):
    """How a card's decision about a *post* reaches the code that owns it.

    The same shape as :class:`ClipDecider` and for the same reason: publishing
    and measuring already have modules that carry the state checks, the audit
    events, the refusal of an empty URL and the kill-switch asymmetry, and a
    second copy of any of that in the control plane would be a second thing to
    keep in step.
    """

    def prepare(self, clip_id: uuid.UUID, account_id: uuid.UUID) -> dict[str, Any]:
        """HUMAN_APPROVED -> PUBLISH_PENDING, and a package for a human."""
        ...

    def confirm(self, post_id: uuid.UUID, *, url: str, actor: Actor) -> dict[str, Any]:
        """PENDING -> LIVE, against the URL the operator pasted back."""
        ...

    def fail(self, post_id: uuid.UUID, *, reason: str, actor: Actor) -> dict[str, Any]:
        """PENDING -> FAILED. Terminal for this attempt."""
        ...

    def observe(self, post_id: uuid.UUID, *, views: int, actor: Actor) -> dict[str, Any]:
        """One observation of a live post, typed in by a human."""
        ...


class TaskPostRecorder:
    """The real one: ``publish_tasks`` and ``measurement_tasks``.

    Imported inside the methods, exactly as :class:`TaskClipDecider` does it -
    both modules pull in the Celery app and the whole worker package, and the
    control plane is imported by the CLI too.

    The kill-switch asymmetry is inherited rather than restated. ``prepare`` is
    the *guarded* entry point, because handing somebody a package to post is
    work the system does and the switch halts it. ``confirm``, ``fail`` and
    ``observe`` are not guarded, because they write down what has already
    happened in the world - a post that is live is live whether or not CROS is
    allowed to make more of them, and refusing to record it would leave the
    picture wrong in the one direction that matters.
    """

    def prepare(self, clip_id: uuid.UUID, account_id: uuid.UUID) -> dict[str, Any]:
        from cros.infrastructure.workers.publish_tasks import prepare_publication_guarded

        return prepare_publication_guarded(clip_id, account_id)

    def confirm(self, post_id: uuid.UUID, *, url: str, actor: Actor) -> dict[str, Any]:
        from cros.infrastructure.workers.publish_tasks import confirm_published

        return confirm_published(post_id, url=url, actor=actor)

    def fail(self, post_id: uuid.UUID, *, reason: str, actor: Actor) -> dict[str, Any]:
        from cros.infrastructure.workers.publish_tasks import record_failure

        return record_failure(post_id, reason=reason, actor=actor)

    def observe(self, post_id: uuid.UUID, *, views: int, actor: Actor) -> dict[str, Any]:
        from cros.core.domain.enums import EvidenceSource
        from cros.infrastructure.workers.measurement_tasks import record_observation

        # HUMAN_ENTRY, always, and never a better-sounding source. This number
        # was read off a screen and typed into a phone; a dispute argued from it
        # has to say so (V7 #6).
        return record_observation(
            post_id,
            actor=actor,
            evidence_source=EvidenceSource.HUMAN_ENTRY,
            views=views,
        )


class RefusingPostRecorder:
    """Records nothing, and says so - the default, for the same reason
    :class:`RefusingClipDecider` is."""

    def _refuse(self, entity_id: uuid.UUID) -> NoReturn:
        raise CrosError(
            "No post recorder is configured, so this card cannot be honoured",
            remediation="construct ControlPlane(post_recorder=TaskPostRecorder())",
            entity_type="post",
            entity_id=str(entity_id),
        )

    def prepare(self, clip_id: uuid.UUID, account_id: uuid.UUID) -> dict[str, Any]:
        self._refuse(clip_id)

    def confirm(self, post_id: uuid.UUID, *, url: str, actor: Actor) -> dict[str, Any]:
        self._refuse(post_id)

    def fail(self, post_id: uuid.UUID, *, reason: str, actor: Actor) -> dict[str, Any]:
        self._refuse(post_id)

    def observe(self, post_id: uuid.UUID, *, views: int, actor: Actor) -> dict[str, Any]:
        self._refuse(post_id)
