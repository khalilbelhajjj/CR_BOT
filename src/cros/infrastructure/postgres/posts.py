"""Publication records (SPEC 26, SPEC 15).

One row per (clip, account, platform) attempt, keyed by a derived idempotency
key rather than a generated one. A retried hand-off recomputes the same key,
finds the row that already exists and returns it, which is what stops one clip
being prepared for the same account twice and - once real adapters exist -
published twice.

``posts`` is also the table M7 measures. Every row here is a thing that has to
be findable again later from the platform's own side, which is why the URL and
the external id are recorded when the operator confirms rather than assumed at
hand-off: at hand-off nothing has been posted, and a row claiming otherwise
would be the first fabricated number in a system built to refuse them.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.domain.enums import PostState, PublishMode
from cros.core.errors import CrosError
from cros.infrastructure.postgres.models import Post


class PostStore:
    def __init__(self, clock: Clock | None = None) -> None:
        self._clock = clock or SystemClock()

    def find_by_key(self, session: Session, idempotency_key: str) -> Post | None:
        return session.execute(
            select(Post).where(Post.idempotency_key == idempotency_key)
        ).scalar_one_or_none()

    def create(
        self,
        session: Session,
        *,
        clip_id: uuid.UUID,
        account_id: uuid.UUID,
        campaign_id: uuid.UUID | None,
        platform: str,
        mode: PublishMode,
        caption: str,
        idempotency_key: str,
        reason: str,
        suggested_tags: list[str] | None = None,
    ) -> tuple[Post, bool]:
        """Record one publication attempt. Returns ``(row, created)``.

        An existing key returns the row that is already there rather than
        raising: preparing the same clip for the same account twice is what a
        retry looks like, and the honest answer to it is the first attempt,
        not an error and certainly not a second post.
        """
        existing = self.find_by_key(session, idempotency_key)
        if existing is not None:
            return existing, False

        row = Post(
            clip_id=clip_id,
            account_id=account_id,
            campaign_id=campaign_id,
            platform=platform,
            mode=mode.value,
            caption=caption,
            # Left NULL when nothing proposed. `[]` would claim a model looked.
            suggested_tags=suggested_tags,
            state=PostState.PENDING.value,
            state_reason=reason,
            state_changed_at=self._clock.now(),
            idempotency_key=idempotency_key,
        )
        session.add(row)
        session.flush()
        return row, True

    def record_live(
        self,
        session: Session,
        post: Post,
        *,
        url: str,
        external_post_id: str | None,
    ) -> Post:
        """What the operator saw after posting it by hand.

        ``published_at`` is set here and nowhere else. It is the timestamp M7
        measures from, and the only moment CROS knows something is actually on
        a platform is when a human says so and shows the URL.
        """
        post.url = url
        post.external_post_id = external_post_id
        post.published_at = self._clock.now()
        return post

    def get(self, session: Session, post_id: uuid.UUID) -> Post:
        row = session.get(Post, post_id)
        if row is None:
            raise CrosError("post not found", entity_type="post", entity_id=str(post_id))
        return row

    def in_state(self, session: Session, state: PostState, *, limit: int = 50) -> list[Post]:
        return list(
            session.execute(
                select(Post)
                .where(Post.state == state.value)
                .order_by(Post.created_at)
                .limit(limit)
            )
            .scalars()
            .all()
        )

    def for_clip(self, session: Session, clip_id: uuid.UUID) -> list[Post]:
        return list(
            session.execute(
                select(Post).where(Post.clip_id == clip_id).order_by(Post.created_at)
            )
            .scalars()
            .all()
        )

    @staticmethod
    def snapshot(row: Post) -> dict[str, Any]:
        """The row as an audit payload."""
        return {
            "post_id": str(row.id),
            "clip_id": str(row.clip_id),
            "account_id": str(row.account_id),
            "platform": row.platform,
            "mode": row.mode,
            "state": row.state,
            "url": row.url,
            "external_post_id": row.external_post_id,
        }


post_store = PostStore()
