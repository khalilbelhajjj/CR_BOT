"""The publishing accounts CROS may allocate work to (SPEC 29, SPEC 49).

An account row is *inventory*, not a decision, which is why this store is much
smaller than the ones beside it: there is no state machine, no versioning and no
cache key. What it does carry is one rule with real consequences.

**Health is asserted by a human and never inferred here.** ``AccountHealth``
defaults to ``UNKNOWN`` and ``UNKNOWN`` blocks allocation, so an account this
store creates is inert until somebody says otherwise. That is SPEC 49 read
literally: an account CROS cannot establish the state of is not a healthy
account, and a store that quietly wrote ``HEALTHY`` on insert - on the entirely
reasonable grounds that a channel created five minutes ago has nothing wrong
with it - would be inventing the one fact the allocation rule exists to check.

Every health change is audited with the reason that came with it, because
"why was this account allocated work in March?" is a question the audit log is
supposed to answer.

Nothing here commits. The caller's ``session_scope`` owns the transaction.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.campaign.eligibility import AccountKPI
from cros.core.clock import Clock, SystemClock
from cros.core.domain.enums import AccountHealth
from cros.core.domain.events import Actor, EntityType, EventType
from cros.core.errors import CrosError
from cros.infrastructure.postgres.audit import AuditLog, audit_log
from cros.infrastructure.postgres.models import Account

#: The metrics eligibility tests. Named once so ``--add`` and ``--set`` cannot
#: drift apart, and so a field added to the brief's audience requirements has
#: exactly one place to be wired in.
MUTABLE_FIELDS: tuple[str, ...] = (
    "followers",
    "niches",
    "primary_country",
    "primary_language",
    "platform_created_at",
    "max_posts_per_day",
    "display_name",
    "external_id",
)


#: What eligibility can test, and the account column each one reads.
#:
#: Here rather than in the CLI because two readers need it - ``cli.accounts
#: --check`` at a terminal and the Telegram account card on a phone - and a
#: second copy is a second list to forget to update when the gate learns to
#: test something new.
TESTABLE_FIELDS: tuple[tuple[str, str], ...] = (
    ("platform", "platform"),
    ("followers", "followers"),
    ("niche", "niches"),
    ("country", "primary_country"),
    ("language", "primary_language"),
    ("account age", "platform_created_at"),
)


class AccountStore:
    def __init__(self, clock: Clock | None = None, audit: AuditLog | None = None) -> None:
        self._clock = clock or SystemClock()
        self._audit = audit or audit_log

    def add(
        self,
        session: Session,
        *,
        platform: str,
        handle: str,
        actor: Actor,
        health: AccountHealth = AccountHealth.UNKNOWN,
        health_reason: str | None = None,
        **fields: Any,
    ) -> Account:
        """Link one channel. Refuses a duplicate rather than updating it.

        ``(platform, handle)`` is unique in the schema, and the friendly
        behaviour - quietly update the existing row - is the wrong one here.
        An operator who runs ``--add`` twice by mistake would silently overwrite
        the metrics on an account already carrying campaign history, and the
        second run is far more likely to be a typo than an intention.
        """
        existing = self.find(session, platform=platform, handle=handle)
        if existing is not None:
            raise CrosError(
                "That account is already linked; use --set to change it",
                platform=platform,
                handle=handle,
                account_id=str(existing.id),
            )

        now = self._clock.now()
        row = Account(
            platform=platform,
            handle=handle,
            health=health.value,
            health_reason=health_reason,
            health_changed_at=now,
            **{key: value for key, value in fields.items() if value is not None},
        )
        session.add(row)
        session.flush()

        self._audit.record(
            session,
            event_type=EventType.ACCOUNT_HEALTH_CHANGED,
            entity_type=EntityType.ACCOUNT,
            entity_id=row.id,
            actor=actor,
            reason=(
                f"Account {platform}:{handle} linked at health {health.value}"
                + (f" - {health_reason}" if health_reason else "")
            ),
            input_={"platform": platform, "handle": handle},
            decision={"health": health.value},
            output=self.snapshot(row),
            occurred_at=now,
        )
        return row

    def update(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        actor: Actor,
        **fields: Any,
    ) -> Account:
        """Refresh what is known about an account.

        Only the fields actually passed are touched. ``None`` means "not
        supplied on this run", never "clear it" - the same convention the rest
        of CROS uses for an absent value, and the one that keeps a command
        refreshing a follower count from wiping a niche nobody mentioned.
        """
        row = self.get(session, account_id)
        changed: dict[str, Any] = {}
        for key, value in fields.items():
            if value is None or key not in MUTABLE_FIELDS:
                continue
            if getattr(row, key) != value:
                changed[key] = value
                setattr(row, key, value)

        if not changed:
            return row

        self._audit.record(
            session,
            event_type=EventType.ACCOUNT_HEALTH_CHANGED,
            entity_type=EntityType.ACCOUNT,
            entity_id=row.id,
            actor=actor,
            reason=f"Account facts refreshed: {', '.join(sorted(changed))}",
            input_={key: _jsonable(value) for key, value in changed.items()},
            decision={"health": row.health},
            output=self.snapshot(row),
            occurred_at=self._clock.now(),
        )
        return row

    def set_health(
        self,
        session: Session,
        account_id: uuid.UUID,
        *,
        health: AccountHealth,
        reason: str,
        actor: Actor,
    ) -> Account:
        """Assert an account's health. A reason is required, not optional.

        This is the single call that decides whether CROS will allocate work to
        a channel, so the audit entry for it has to be readable a year later by
        somebody asking why a banned account was still in rotation.
        """
        row = self.get(session, account_id)
        previous = row.health
        now = self._clock.now()
        row.health = health.value
        row.health_reason = reason
        row.health_changed_at = now

        self._audit.record(
            session,
            event_type=EventType.ACCOUNT_HEALTH_CHANGED,
            entity_type=EntityType.ACCOUNT,
            entity_id=row.id,
            actor=actor,
            reason=reason,
            input_={"from_health": previous},
            decision={"health": health.value},
            output=self.snapshot(row),
            occurred_at=now,
        )
        return row

    # =========================================================================
    # Reads
    # =========================================================================

    def get(self, session: Session, account_id: uuid.UUID) -> Account:
        row = session.get(Account, account_id)
        if row is None:
            raise CrosError("account not found", entity_type="account", entity_id=str(account_id))
        return row

    def find(self, session: Session, *, platform: str, handle: str) -> Account | None:
        return session.execute(
            select(Account).where(Account.platform == platform, Account.handle == handle)
        ).scalar_one_or_none()

    def all(self, session: Session) -> list[Account]:
        return list(
            session.execute(select(Account).order_by(Account.platform, Account.handle))
            .scalars()
            .all()
        )

    @staticmethod
    def snapshot(row: Account) -> dict[str, Any]:
        """The account as the audit log records it."""
        return {
            "account_id": str(row.id),
            "platform": row.platform,
            "handle": row.handle,
            "health": row.health,
            "followers": row.followers,
            "niches": list(row.niches) if row.niches is not None else None,
            "country": row.primary_country,
            "language": row.primary_language,
            "platform_created_at": _jsonable(row.platform_created_at),
            "max_posts_per_day": row.max_posts_per_day,
        }


def _jsonable(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def account_kpi(row: Account, now: datetime) -> AccountKPI:
    """One account row as the pure projection every gate reads it through.

    Here rather than beside any one caller, because there are now three and they
    are in different layers: the eligibility gate, the scorer's capacity view,
    and the publisher asking whether a channel meets the brief it is about to
    post against. A second copy of this would be a second place for
    ``primary_country`` to be mapped onto ``country`` slightly differently.

    ``account_age_days`` is derived rather than stored, so it is right on the
    day it is read instead of on the day it was written - and it is ``None``
    when the platform creation date was never established, which the gate reads
    as unknown rather than as new.
    """
    age_days: int | None = None
    if row.platform_created_at is not None:
        age_days = max((now - row.platform_created_at).days, 0)
    return AccountKPI(
        account_id=row.id,
        platform=row.platform,
        health=AccountHealth(row.health),
        followers=row.followers,
        niches=tuple(row.niches) if row.niches is not None else None,
        country=row.primary_country,
        language=row.primary_language,
        account_age_days=age_days,
        max_posts_per_day=row.max_posts_per_day,
        handle=row.handle,
    )


account_store = AccountStore()
