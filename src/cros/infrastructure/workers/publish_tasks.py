"""Publishing an approved clip (SPEC 26, SPEC 6.1, M6).

Two steps and a human between them::

    HUMAN_APPROVED --prepare_publication--> PUBLISH_PENDING
                                              (a person posts it by hand)
    PUBLISH_PENDING --confirm_published--> PUBLISHED
                    --record_failure-----> PUBLISH_FAILED

M6's scope line is "publisher adapters, assisted mode, idempotent publication".
The *adapters* are blocked on developer access that does not exist yet (open
questions 2 and 4). Assisted mode is not, and never was: it calls no API, holds
no token, and needs no audit, because the final action is a person uploading a
file. What is built here is the part that can be built honestly today.

**Nothing here claims anything was published.** ``prepare_publication`` hands a
package to a human and records a post in ``PENDING``; only
``confirm_published`` - a human, with a URL - moves anything to ``PUBLISHED``.
A step that optimistically marked a clip published would put the first
fabricated fact into the exact table M7 exists to measure.

**The kill switch stops preparation and does not stop confirmation.** The same
asymmetry the clip decisions carry: preparing is work the system does and is
halted, but a clip that a human already posted is *already public*, and refusing
to record that would leave CROS's picture of the world wrong in the direction
that matters - a live post it does not know about cannot be measured, disputed
or taken down.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from cros.campaign.eligibility import fails_brief
from cros.core.clock import SystemClock
from cros.core.content.tagger import TagSuggester
from cros.core.content.tags import TagPlan, assemble
from cros.core.domain.enums import (
    AccountHealth,
    ClipState,
    EvidenceSource,
    PostState,
    PublishMode,
)
from cros.core.domain.events import Actor, EventType
from cros.core.domain.rules_spec import ContentConstraints
from cros.core.errors import CrosError
from cros.core.logging import get_logger
from cros.core.ports.publisher import AssistedPackage, Publisher, PublishRequest
from cros.core.services.idempotency import publish_key
from cros.infrastructure.postgres.accounts import account_kpi, account_store
from cros.infrastructure.postgres.campaign_rules import campaign_rules_store
from cros.infrastructure.postgres.clips import clip_store
from cros.infrastructure.postgres.costs import cost_store
from cros.infrastructure.postgres.models import Moment, Post
from cros.infrastructure.postgres.posts import post_store
from cros.infrastructure.postgres.session import session_scope
from cros.infrastructure.postgres.transitions import transition_service
from cros.infrastructure.workers import measurement_tasks
from cros.infrastructure.workers.asset_tasks import reclaim_sources_for_clip
from cros.infrastructure.workers.celery_app import celery_app
from cros.infrastructure.workers.guards import critical_task

logger = get_logger(__name__)

_SYSTEM = Actor.system("publish_pipeline")
_clock = SystemClock()


def utc_now() -> datetime:
    """The clock this module reads. One name, so a test can freeze it."""
    return _clock.now()


# =============================================================================
# Provider wiring
# =============================================================================

#: The fallback per platform: what publishes for an account with no credential
#: of its own. Declared, never defaulted - the same rule the renderer and the
#: LLM follow. An unset platform refuses rather than falling back to something
#: that would produce a publication nobody specified. In practice this is the
#: assisted publisher, which needs no token and serves any number of accounts
#: because the final action is a person's.
_publishers: dict[str, Publisher] = {}

#: One publisher per *account*, for the accounts that have a credential.
#:
#: **The registry was per platform, and that was a one-account assumption
#: wearing a platform's name.** Two Instagram accounts share a platform and do
#: not share a token: publishing to either through one process-wide publisher
#: puts both videos on whichever account issued it, while the audit trail, the
#: campaign submission and the operator all name the other. The failure is
#: silent and it is the expensive kind - the same one ``owner_channel`` exists
#: to catch after the fact.
#:
#: Keyed by account rather than by (platform, handle) because the account row
#: is what every caller already holds, and because two accounts on one platform
#: are not distinguished by anything else CROS is sure of.
_account_publishers: dict[uuid.UUID, Publisher] = {}


def configure_publishers(*publishers: Publisher) -> None:
    """Register the fallback publisher for each platform.

    Unchanged in meaning: this is what serves an account nobody has linked a
    credential for, which is every account until one is imported.
    """
    for publisher in publishers:
        _publishers[publisher.platform] = publisher


def configure_account_publisher(account_id: uuid.UUID, publisher: Publisher) -> None:
    """Register the publisher that holds *this account's* credential.

    Last registration wins, like the platform registry, so re-wiring after a
    credential is rotated replaces rather than duplicates.
    """
    _account_publishers[account_id] = publisher


def reset_publishers() -> None:
    _publishers.clear()
    _account_publishers.clear()


#: Optional, unlike the publishers. Unset means posts carry the tags the brief
#: required and nothing else - which is what CROS did before this existed and is
#: a complete, correct post. A machine with no model key must still be able to
#: hand a clip to a human.
_tagger: TagSuggester | None = None


def configure_tagger(tagger: TagSuggester | None) -> None:
    """Declare who proposes tags, or that nobody does."""
    global _tagger
    _tagger = tagger


def reset_tagger() -> None:
    global _tagger
    _tagger = None


def _require_publisher(platform: str, account_id: uuid.UUID | None = None) -> Publisher:
    """The publisher for this account, or the platform's fallback.

    **The account is asked about first**, because a credential belongs to an
    account and not to a platform. With one linked account the two answers are
    the same by luck; with two they are the same by assumption, and the failure
    is a video on the wrong channel with every record naming the right one.

    Falling back to the platform is not a compromise: an account with no
    credential is exactly what the assisted publisher is for, and it serves any
    number of accounts because the final action is a person's.
    """
    if account_id is not None:
        owned = _account_publishers.get(account_id)
        if owned is not None:
            return owned

    publisher = _publishers.get(platform)
    if publisher is None:
        raise CrosError(
            f"No publisher is configured for {platform}",
            remediation=(
                "call configure_publishers(AssistedPublisher(platform, storage=...)); "
                "there is no default, because a default would decide how something "
                "gets published"
            ),
            platform=platform,
        )
    return publisher


# =============================================================================
# 1. Prepare
# =============================================================================


def prepare_publication(clip_id: uuid.UUID, account_id: uuid.UUID) -> dict[str, Any]:
    """HUMAN_APPROVED -> PUBLISH_PENDING, and a package for a human.

    Idempotent on ``(clip, account, platform)``. Preparing the same clip for the
    same account twice returns the first attempt rather than a second post -
    once real adapters exist that is the difference between one upload and two,
    and it should not start being true only then.
    """
    with session_scope() as session:
        clip = clip_store.get(session, clip_id)
        account = account_store.get(session, account_id)
        _require_publishable(account)
        _require_brief_fit(session, clip, account)
        platform = account.platform
        publisher = _require_publisher(platform, account_id)

        key = publish_key(clip_id, account_id, platform)
        existing = post_store.find_by_key(session, key)
        if existing is not None:
            logger.info("publish.already_prepared", clip_id=str(clip_id), post_id=str(existing.id))
            return _prepared(
                existing,
                _package(session, publisher, clip, account, existing),
                _unenforced_clauses(session, clip),
            )

        _require_clip_state(clip, ClipState.HUMAN_APPROVED)
        if clip.storage_key is None:
            raise CrosError(
                "the clip has no rendered file to publish",
                entity_type="clip",
                entity_id=str(clip_id),
            )

        caption = _caption(_constraints(session, clip))
        post, _created = post_store.create(
            session,
            clip_id=clip_id,
            account_id=account_id,
            campaign_id=clip.campaign_id,
            platform=platform,
            mode=publisher.capability(),
            caption=caption,
            idempotency_key=key,
            reason=f"Prepared for manual publication on {platform}.",
            # Once, here, and never again for this post: a suggestion describes
            # the clip, and the clip does not change. Re-deriving it on every
            # re-read would pay a model for an answer that cannot have moved.
            suggested_tags=_suggest_tags(session, clip, platform),
        )

        transition_service.transition(
            session,
            entity_type="clip",
            entity_id=clip_id,
            to_state=ClipState.PUBLISH_PENDING,
            expected_from=ClipState.HUMAN_APPROVED,
            actor=_SYSTEM,
            reason=(
                f"Prepared for {publisher.capability().value} publication on "
                f"{platform} as {account.handle}."
            ),
            event_type=EventType.PUBLISH_REQUESTED,
            output=post_store.snapshot(post),
        )
        package = _package(session, publisher, clip, account, post)
        unenforced = _unenforced_clauses(session, clip)

    logger.info(
        "publish.prepared",
        clip_id=str(clip_id),
        post_id=str(post.id),
        platform=platform,
        mode=publisher.capability().value,
    )
    return _prepared(post, package, unenforced)


def publication_package(post_id: uuid.UUID) -> dict[str, Any]:
    """The package for an attempt that has already been recorded.

    Read-only, and it exists because the link inside a package **expires**. The
    URL handed over at preparation is presigned and short-lived (SPEC 39), so an
    operator who prepared a post yesterday and is only now at their phone has a
    dead link and, until this, no way to get a live one that did not involve
    preparing something again.

    The obligations are re-derived rather than replayed, exactly as
    :func:`_package` derives them at hand-off: if the brief has been re-parsed
    since, what the caption must carry is what it must carry *now*. Publishing
    against a stale disclosure is the failure that matters.
    """
    with session_scope() as session:
        post = post_store.get(session, post_id)
        _require_post_state(post, PostState.PENDING)
        clip = clip_store.get(session, post.clip_id)
        account = account_store.get(session, post.account_id)
        # Health is checked here too, and for the reason it is checked before
        # the idempotency lookup in ``prepare_publication``: handing somebody
        # the file for a channel that has since been quarantined is exactly how
        # a post goes up from a channel nobody may post from.
        _require_publishable(account)
        publisher = _require_publisher(post.platform, post.account_id)
        _require_credential_matches(account, publisher)
        return _prepared(
            post,
            _package(session, publisher, clip, account, post),
            _unenforced_clauses(session, clip),
        )


# =============================================================================
# 2. Confirm, or not
# =============================================================================


def publish_now(post_id: uuid.UUID, *, actor: Actor) -> dict[str, Any]:
    """Upload a prepared post to the platform, for real, and record what came back.

    **This is the call the automatic adapters were written for, and until now
    nothing made it.** ``YouTubePublisher`` shipped, was wired, and declared
    ``OFFICIAL_API`` to the risk gate - which is a claim that CROS can publish
    without a human - while ``prepare_publication`` built an assisted package
    on every path. The adapter had no caller. The claim was true of the code
    and false of the system.

    The order below is the whole safety argument, and it is the same one
    ``confirm_published`` makes for a human's upload:

    **The row is claimed before the network call.** ``PENDING -> SUBMITTED``
    happens first, in its own transaction, so a second worker - or a retry, or
    an impatient operator - finds the post already claimed and refuses. This is
    the only guard there is: the platform has no idempotency key, so nothing on
    the far side will refuse a duplicate upload. A crash between the claim and
    the answer leaves the post at ``SUBMITTED``, which is exactly right: it says
    "an upload was started and nobody knows how it ended", and it is a state a
    human can see and resolve rather than a silent gap.

    **The cost is recorded whatever happens.** A failed upload still spent
    quota, and quota is what actually limits this - YouTube grants 10,000 units
    a day against 1,600 per upload, which is six.

    ``record_failure`` is not called on an error here. It is terminal for the
    attempt, and an upload that failed *after* the claim may or may not have
    created a video: deciding that from an exception would be inventing a fact.
    A human resolves a stuck ``SUBMITTED`` post by looking at the channel.
    """
    with session_scope() as session:
        post = post_store.get(session, post_id)
        _require_post_state(post, PostState.PENDING)
        platform = post.platform
        publisher = _require_publisher(platform, post.account_id)

        if publisher.capability() is not PublishMode.OFFICIAL_API:
            raise CrosError(
                f"{platform} has no automatic publisher on this machine",
                remediation=(
                    f"Hand it to a human instead: python -m cros.cli.publish --package {post_id}"
                ),
                entity_type="post",
                entity_id=str(post_id),
            )

        clip = clip_store.get(session, post.clip_id)
        account = account_store.get(session, post.account_id)
        constraints = _constraints(session, clip)
        plan = _tag_plan(constraints, post.suggested_tags)
        request = PublishRequest(
            clip_id=post.clip_id,
            account_id=post.account_id,
            platform=platform,
            media_key=clip.storage_key or "",
            caption=post.caption or "",
            hashtags=plan.all_tags,
            mentions=() if constraints is None else constraints.required_mentions,
            idempotency_key=post.idempotency_key,
            metadata={"handle": account.handle},
        )

        # Claimed before anything leaves the machine.
        transition_service.transition(
            session,
            entity_type="post",
            entity_id=post_id,
            to_state=PostState.SUBMITTED,
            expected_from=PostState.PENDING,
            actor=actor,
            reason=f"Uploading to {platform} automatically.",
            event_type=EventType.PUBLISH_REQUESTED,
        )

    # Outside the transaction: this is minutes of upload, not a query.
    call = publisher.publish(request)

    with session_scope() as session:
        if not call.usage.cost.is_zero or call.usage.units:
            cost_store.record(
                session,
                call.usage,
                post_id=post_id,
                fallback_identity={"post": post_id, "purpose": "publish"},
            )

        result = call.result
        if not result.published:
            raise CrosError(
                f"{platform} did not report the upload as published",
                entity_type="post",
                entity_id=str(post_id),
            )

        post = post_store.get(session, post_id)
        url = result.url or ""
        post_store.record_live(session, post, url=url, external_post_id=result.external_post_id)
        transition_service.transition(
            session,
            entity_type="post",
            entity_id=post_id,
            to_state=PostState.LIVE,
            expected_from=PostState.SUBMITTED,
            actor=actor,
            reason=f"Published automatically at {url or result.external_post_id}.",
            event_type=EventType.PUBLISHED,
            output=post_store.snapshot(post),
        )
        transition_service.transition(
            session,
            entity_type="clip",
            entity_id=post.clip_id,
            to_state=ClipState.PUBLISHED,
            expected_from=ClipState.PUBLISH_PENDING,
            actor=actor,
            reason=f"Published on {platform} at {url or result.external_post_id}.",
            event_type=EventType.PUBLISHED,
        )
        clip_id = post.clip_id

    # The first reading, taken at publication rather than at the first sweep.
    # Outside the transaction above on purpose: it goes through
    # ``record_observation``, the same door every other reading uses, so it
    # gets the same checks - the post must be live, and the reading must not
    # predate it. Both are true here by construction, and asserting them
    # anyway is cheaper than a second path that could stop being true.
    if result.visibility is not None:
        measurement_tasks.record_observation(
            post_id,
            actor=actor,
            evidence_source=EvidenceSource.OFFICIAL_API,
            visibility=result.visibility,
            raw=dict(call.raw),
        )

    logger.info(
        "publish.published",
        post_id=str(post_id),
        clip_id=str(clip_id),
        platform=platform,
        url=url,
        external_post_id=result.external_post_id,
        units=dict(call.usage.units),
    )
    # The same housekeeping as the assisted path: once a clip is live, the
    # gigabytes it was cut from are dead weight. Never raises.
    reclaim_sources_for_clip(clip_id)
    return {
        "post_id": str(post_id),
        "clip_id": str(clip_id),
        "state": PostState.LIVE.value,
        "url": url,
        "external_post_id": result.external_post_id,
        # What the platform said, or ``None`` where it said nothing. Not the
        # configured request: the caller reports this to a person, and telling
        # them what was asked for when the answer is on hand is how the first
        # post spent three days private without anybody knowing.
        "visibility": result.visibility.value.lower() if result.visibility else None,
    }


def confirm_published(
    post_id: uuid.UUID,
    *,
    url: str,
    actor: Actor,
    external_post_id: str | None = None,
) -> dict[str, Any]:
    """A human posted it, and here is where it lives.

    The URL is required and not optional. It is the only handle CROS has on a
    post it did not make: M7 measures from it, a dispute is argued from it, and
    a takedown is checked against it. A confirmation without one would record
    that something exists somewhere.
    """
    if not url.strip():
        raise CrosError(
            "a confirmation needs the URL of the published post; it is what M7 "
            "measures and what a dispute is argued from",
            entity_type="post",
            entity_id=str(post_id),
        )

    with session_scope() as session:
        post = post_store.get(session, post_id)
        _require_post_state(post, PostState.PENDING)

        post_store.record_live(session, post, url=url.strip(), external_post_id=external_post_id)

        # Two transitions for two facts: a human submitted it, and it is live.
        # In assisted mode they happen in the same breath, but they are
        # different claims and the second is the one M7 reads.
        transition_service.transition(
            session,
            entity_type="post",
            entity_id=post_id,
            to_state=PostState.SUBMITTED,
            expected_from=PostState.PENDING,
            actor=actor,
            reason="Posted by hand by the operator.",
            event_type=EventType.PUBLISHED,
        )
        transition_service.transition(
            session,
            entity_type="post",
            entity_id=post_id,
            to_state=PostState.LIVE,
            expected_from=PostState.SUBMITTED,
            actor=actor,
            reason=f"Confirmed live at {url.strip()}.",
            event_type=EventType.PUBLISHED,
            output=post_store.snapshot(post),
        )
        transition_service.transition(
            session,
            entity_type="clip",
            entity_id=post.clip_id,
            to_state=ClipState.PUBLISHED,
            expected_from=ClipState.PUBLISH_PENDING,
            actor=actor,
            reason=f"Published on {post.platform} at {url.strip()}.",
            event_type=EventType.PUBLISHED,
        )
        clip_id = post.clip_id

    logger.info("publish.confirmed", post_id=str(post_id), clip_id=str(clip_id), url=url)
    # Housekeeping, and deliberately after the return value is settled: source
    # footage is the largest thing CROS stores and is dead weight once a clip
    # cut from it is live. It never raises - see `reclaim_sources_for_clip`.
    reclaim_sources_for_clip(clip_id)
    return {"post_id": str(post_id), "clip_id": str(clip_id), "state": PostState.LIVE.value}


def record_failure(post_id: uuid.UUID, *, reason: str, actor: Actor) -> dict[str, Any]:
    """It did not get posted, and why.

    Terminal for this attempt. Trying again means a *new* attempt against a
    different account or a re-rendered clip, so the reason is the only record
    of what went wrong with this one - the same bargain a clip rejection makes.
    """
    if not reason.strip():
        raise CrosError(
            "a publication failure needs a reason; nothing else records what stopped it",
            entity_type="post",
            entity_id=str(post_id),
        )

    with session_scope() as session:
        post = post_store.get(session, post_id)
        _require_post_state(post, PostState.PENDING)

        transition_service.transition(
            session,
            entity_type="post",
            entity_id=post_id,
            to_state=PostState.FAILED,
            expected_from=PostState.PENDING,
            actor=actor,
            reason=reason,
            event_type=EventType.PUBLISH_FAILED,
        )
        transition_service.transition(
            session,
            entity_type="clip",
            entity_id=post.clip_id,
            to_state=ClipState.PUBLISH_FAILED,
            expected_from=ClipState.PUBLISH_PENDING,
            actor=actor,
            reason=reason,
            event_type=EventType.PUBLISH_FAILED,
        )
        clip_id = post.clip_id

    logger.info("publish.failed", post_id=str(post_id), clip_id=str(clip_id), reason=reason)
    return {"post_id": str(post_id), "clip_id": str(clip_id), "state": PostState.FAILED.value}


# =============================================================================
# Helpers
# =============================================================================


def _package(
    session: Session, publisher: Publisher, clip: Any, account: Any, post: Post
) -> AssistedPackage:
    """Build the manual package for an already-recorded attempt.

    The hashtags and mentions are read from the brief here rather than stored
    on the post, so a re-read after the brief was re-parsed reflects what the
    campaign requires *now*. The caption on the row is what was recorded at
    hand-off; the obligations are re-derived, because publishing against a
    stale disclosure is the failure that matters.
    """
    constraints = _constraints(session, clip)
    plan = _tag_plan(constraints, post.suggested_tags)
    return publisher.prepare_assisted(
        PublishRequest(
            clip_id=post.clip_id,
            account_id=post.account_id,
            platform=post.platform,
            media_key=clip.storage_key or "",
            caption=post.caption or "",
            hashtags=plan.all_tags,
            mentions=() if constraints is None else constraints.required_mentions,
            idempotency_key=post.idempotency_key,
            metadata={"handle": account.handle},
        )
    )


def _tag_plan(constraints: ContentConstraints | None, stored: list[str] | None) -> TagPlan:
    """The brief's obligations, plus what was proposed, minus what it forbids.

    **The forbidden list is applied here and, before this existed, nowhere.** It
    has been parsed out of briefs since M1 and thrown away at every use site: a
    campaign could say "never name a competitor", CROS would record that
    faithfully, and then post the tag anyway.

    Obligations are re-read from the campaign's *current* rules while
    suggestions come off the row, and the asymmetry is deliberate: what a brief
    demands can change under a re-parse and the package must reflect what is
    required now, whereas what a clip is about was settled when it was cut.

    A brief that both requires and forbids a tag comes back unpostable. Nothing
    here resolves that - both readings came from one parse of one piece of
    prose, and a merge function is not where a legal contradiction gets settled.
    """
    if constraints is None:
        return TagPlan(suggested=tuple(stored or ()))
    return assemble(
        required=constraints.required_hashtags,
        forbidden=constraints.forbidden_hashtags,
        suggested=stored or (),
    )


def _suggest_tags(session: Session, clip: Any, platform: str) -> list[str] | None:
    """Propose tags from what this clip actually says, or return ``None``.

    ``None`` rather than ``[]`` whenever nobody looked - no tagger configured,
    no moment to read, no excerpt on it. The difference is what stops a later
    read from paying for a model call that already came back empty.

    The transcript used is the *moment's* excerpt, not the whole asset's: a clip
    is one moment, and tagging it from an hour of unrelated speech would produce
    tags for a video nobody is publishing.
    """
    if _tagger is None:
        return None

    # An *edited* clip has no moment behind it - its cuts were chosen from
    # transcript segments - so its words live on the clip row itself. Without
    # this branch every edited clip silently skipped tagging and carried only
    # the hashtags the brief demanded.
    if clip.assembled_from:
        excerpt = " ".join(str(piece.get("text") or "") for piece in clip.assembled_from).strip()
    elif clip.moment_id is not None:
        moment = session.get(Moment, clip.moment_id)
        excerpt = (moment.transcript_excerpt or "") if moment is not None else ""
    else:
        return None

    if not excerpt.strip():
        return None

    call = _tagger.suggest(
        transcript=excerpt,
        platform=platform,
        duration_s=clip.duration_s,
    )
    if call.result.is_empty:
        logger.info("publish.no_tags_suggested", reason=call.result.reason)
    # `[]` from here is a real answer: a model looked and found nothing.
    return list(call.result.tags)


def _prepared(
    post: Post, package: AssistedPackage, unenforced: tuple[str, ...] = ()
) -> dict[str, Any]:
    """The package as data, obligations included.

    ``unenforced`` is part of the package rather than an extra lookup at each
    surface, so the phone, the terminal and anything written later describe one
    publication with one set of obligations. Re-derived on every read for the
    reason the caption is: the brief can have been re-parsed since, and what
    must accompany a post is what must accompany it now.
    """
    return {
        "post_id": str(post.id),
        "clip_id": str(post.clip_id),
        "state": post.state,
        "platform": post.platform,
        "mode": post.mode,
        "media_url": package.media_url,
        "caption": package.caption,
        "instructions": list(package.instructions),
        "unenforced_clauses": list(unenforced),
    }


def _unenforced_clauses(session: Session, clip: Any) -> tuple[str, ...]:
    """What this campaign's brief demands that nothing in CROS applies.

    The clauses the parser could not map onto the schema, verbatim. They travel
    with the package because publication is where several of them can only be
    honoured - a link in the channel bio, a pinned comment carrying a referral
    code that a brief makes a *condition of payout* - and by then the campaign
    card that showed them was read days ago, on another screen.

    Not filtered down to the ones that look publication-shaped. CROS could not
    map these onto its own schema, so it is in no position to sort them into
    the ones that matter here and the ones that do not, and a filter that got
    it wrong would drop an obligation while looking thorough.
    """
    if clip.campaign_id is None:
        return ()
    row = campaign_rules_store.current(session, clip.campaign_id)
    if row is None:
        return ()
    return campaign_rules_store.spec_of(row).unparsed_clauses


def _constraints(session: Session, clip: Any) -> ContentConstraints | None:
    """The brief's content rules for this clip, or ``None``.

    ``None`` for a clip cut from an asset that belongs to no campaign, which is
    legitimate: the operator is publishing something of their own, and there is
    no brief to obey.
    """
    if clip.campaign_id is None:
        return None
    row = campaign_rules_store.current(session, clip.campaign_id)
    if row is None:
        return None
    return campaign_rules_store.spec_of(row).content


def _caption(constraints: ContentConstraints | None) -> str:
    """The parts of the caption the *brief* mandates, and nothing else.

    Not the render plan: ``render_plan.captions`` is the burned-in subtitle
    spec, which is a property of the video rather than of the post. What a
    brief actually dictates about the words under a post is the disclosure and
    the call to action, and those are obligations - a missing paid-partnership
    disclosure is an undisclosed advertisement.

    What it does *not* do is write the post for the operator. An empty result
    means the brief mandated no wording, and the operator supplies their own;
    a sentence CROS invented would be a claim the advertiser never made.
    """
    if constraints is None:
        return ""
    parts = [
        text
        for text in (constraints.required_disclosure, constraints.required_cta)
        if text and text.strip()
    ]
    return " ".join(part.strip() for part in parts)


def _require_credential_matches(account: Any, publisher: Any) -> None:
    """Refuse to upload as an account the credential does not open.

    **Checked here and not at preparation**, because preparing is writing a row
    and uploading is putting a video on somebody's channel. Only the second one
    is irreversible.

    Silent when either side is unknown, and that is the conservative half. Every
    account CROS has today carries no ``external_id``, so refusing on absence
    would stop a working system to prevent a failure that has not happened. It
    refuses only on a *disagreement*, which is the case where uploading would
    put the video on one channel while the audit trail, the campaign submission
    and the operator all name another.

    Run ``cros.cli.accounts --verify <id>`` to turn the unknown into a check.
    """
    recorded = getattr(account, "external_id", None)
    owner_of = getattr(publisher, "owner_channel", None)
    if not recorded or not callable(owner_of):
        return

    try:
        owner_id, _title = owner_of()
    except CrosError as exc:
        # An unreachable platform is not evidence of a mismatch. The upload
        # below will fail on its own and say so in its own terms.
        logger.warning("publish.owner_check_unavailable", error=str(exc))
        return

    if owner_id != recorded:
        raise CrosError(
            "the stored credential does not open this account",
            entity_type="account",
            entity_id=str(account.id),
            credential_opens=owner_id,
            account_is=recorded,
            remediation=(
                "publishing would put the video on the credential's channel while "
                "recording it against this one; re-issue the grant for this account, "
                "or publish as the account the grant belongs to"
            ),
        )


def _require_publishable(account: Any) -> None:
    """Only a channel declared fit to publish may be posted as (SPEC 29, 49).

    Checked *before* the idempotency lookup, not only before a first
    preparation. What this refuses is handing a package to a human, and a
    channel that fell to ``QUARANTINE`` after an attempt was recorded is one
    the operator must not post as now - re-reading an existing attempt is
    exactly how they would be handed the link a second time.

    ``WATCH`` passes: it is a channel worth watching, not one withdrawn from
    service, and the distinction is the enum's own
    (:attr:`AccountHealth.allows_publication`). ``UNKNOWN`` does not, which is
    the whole point of a health field that starts there - an account CROS knows
    nothing about is not an account it may publish as.

    The clip stays where it is. Preparation never began, so there is nothing to
    unwind and no post row claiming an attempt that was not made.
    """
    health = AccountHealth(account.health)
    if health.allows_publication:
        return

    raise CrosError(
        f"account {account.handle} is {health.value} and may not be published as",
        remediation=(
            "publish as a different account, or - if this one is fit again - say so "
            f"with: python -m cros.cli.accounts --health {account.id} "
            '--state HEALTHY --reason "..."'
        ),
        entity_type="account",
        entity_id=str(account.id),
        health=health.value,
    )


def _require_brief_fit(session: Session, clip: Any, account: Any) -> None:
    """The channel has to meet the audience the advertiser wrote down (SPEC 17).

    This is the missing half of allocation, and it is the half worth having.
    Nothing here *chooses* a channel - see the module note below - but a post
    made from a channel the brief rejects is unpayable, and the campaign that
    refuses to credit it is the only thing that would ever have said so. CROS
    knew at the eligibility gate and, until this, threw the answer away into an
    audit payload.

    Recomputed rather than read back from that gate, deliberately. The gate ran
    against the inventory as it was on the day the campaign was scored; what
    matters here is whether *this* channel meets the brief *now*, and both the
    account row and the parsed spec can have moved since. A stored verdict would
    be a fact about a Tuesday.

    Three outcomes and the middle one is the one to get right:

    * **No campaign, or no spec on file.** Nothing is known to be required, so
      nothing is refused. A clip cut from an asset that belongs to no campaign
      is legitimate - the operator is publishing something of their own.
    * **The brief states a requirement this channel fails**, including one whose
      value nobody has established. Refused. An unknown metric is not a pass:
      the eligibility engine's own rule is that a stated requirement is not
      cleared by guessing a number that would clear it.
    * **It fits.** Nothing is said.

    Health is *not* asked here, and that is why :func:`fails_brief` exists
    separately from ``check``: allocation wants ``HEALTHY`` alone and publication
    accepts ``WATCH`` too, so asking the whole gate would refuse every ``WATCH``
    channel as a side effect of asking about the brief.
    ``_require_publishable`` above owns that question and has already answered it.
    """
    if clip.campaign_id is None:
        return
    row = campaign_rules_store.current(session, clip.campaign_id)
    if row is None:
        return

    rules = campaign_rules_store.spec_of(row)
    rejection = fails_brief(rules, account_kpi(account, utc_now()))
    if rejection is None:
        return

    raise CrosError(
        f"{rejection.label} does not meet this campaign's requirements: {rejection.detail}",
        remediation=(
            "publish as a channel that does, or - if this one does and CROS has "
            "stale figures for it - refresh them with: python -m cros.cli.accounts "
            f"--set {account.id} ..."
        ),
        entity_type="account",
        entity_id=str(account.id),
        code_detail=rejection.code,
        campaign_id=str(clip.campaign_id),
    )


def _require_clip_state(clip: Any, expected: ClipState) -> None:
    if clip.state != expected.value:
        raise CrosError(
            "clip is not in the expected state",
            entity_type="clip",
            entity_id=str(clip.id),
            expected=expected.value,
            actual=clip.state,
        )


def _require_post_state(post: Post, expected: PostState) -> None:
    if post.state != expected.value:
        raise CrosError(
            "post is not in the expected state",
            entity_type="post",
            entity_id=str(post.id),
            expected=expected.value,
            actual=post.state,
        )


# =============================================================================
# Kill-switch-guarded entry points
#
# Preparing is guarded; confirming and recording a failure are not. A clip a
# human already posted is already public, and refusing to write that down would
# leave CROS's picture of the world wrong in the one direction that matters.
# =============================================================================

prepare_publication_guarded = critical_task("prepare_publication")(prepare_publication)
#: Guarded for the same reason, and more so: this one puts a video on a
#: platform. An operator who has just thrown the kill switch is not asking
#: for one more upload.
publish_now_guarded = critical_task("publish_now")(publish_now)


@celery_app.task(name="cros.critical.publish_now")
def publish_now_task(post_id: str, actor: str = "SYSTEM:worker") -> dict[str, Any]:
    return publish_now_guarded(uuid.UUID(post_id), actor=Actor.system(actor))


@celery_app.task(name="cros.critical.prepare_publication")
def prepare_publication_task(clip_id: str, account_id: str) -> dict[str, Any]:
    return prepare_publication_guarded(uuid.UUID(clip_id), uuid.UUID(account_id))


__all__ = [
    "configure_publishers",
    "confirm_published",
    "prepare_publication",
    "prepare_publication_guarded",
    "prepare_publication_task",
    "publication_package",
    "publish_now",
    "publish_now_guarded",
    "record_failure",
    "reset_publishers",
]
