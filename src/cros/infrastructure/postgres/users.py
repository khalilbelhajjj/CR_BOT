"""Who may sign in to the dashboard, and the few things that change about them.

Functions over a session rather than a class with injected collaborators: a
user row has no state machine and no audit of its own beyond the log line the
caller writes, and the two callers - the login route and ``cli.users`` - want
the same four operations.

Nothing here commits. The caller's ``session_scope`` owns the transaction.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from cros.core.errors import CrosError
from cros.infrastructure.postgres.models import User
from cros.infrastructure.security.passwords import (
    MIN_PASSWORD_LENGTH,
    hash_password,
    verify_password,
)

ADMIN: Final = "admin"
MEMBER: Final = "member"
#: A friend whose PC makes the videos of the campaigns he makes (2026-11-27).
MAKER: Final = "maker"
ROLES: Final = (ADMIN, MEMBER, MAKER)

# Spent on an unknown e-mail so that "no such user" and "wrong password" take
# the same time, and the login form cannot be used to list who has an account.
_DECOY_HASH: Final = hash_password("decoy password, never matches anything real")


@dataclass(frozen=True, slots=True)
class SignedIn:
    """A user as a request sees one: no hash, nothing to write back."""

    user_id: uuid.UUID
    email: str
    display_name: str
    role: str

    @property
    def is_admin(self) -> bool:
        return self.role == ADMIN

    @property
    def is_maker(self) -> bool:
        return self.role == MAKER


def _view(user: User) -> SignedIn:
    return SignedIn(
        user_id=user.id, email=user.email, display_name=user.display_name, role=user.role
    )


def _normalise(email: str) -> str:
    return email.strip().lower()


def _check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise CrosError(f"A password needs at least {MIN_PASSWORD_LENGTH} characters.")


def count(session: Session) -> int:
    return int(session.execute(select(func.count()).select_from(User)).scalar_one())


def add(session: Session, *, email: str, display_name: str, role: str, password: str) -> SignedIn:
    address = _normalise(email)
    if "@" not in address:
        raise CrosError("That is not an e-mail address.", email=email)
    if role not in ROLES:
        raise CrosError(f"Role must be one of {', '.join(ROLES)}.", role=role)
    _check_password(password)
    if session.execute(select(User.id).where(User.email == address)).first() is not None:
        raise CrosError("There is already an account with that e-mail.", email=address)
    user = User(
        email=address,
        display_name=display_name.strip() or address,
        role=role,
        password_hash=hash_password(password),
        session_epoch=0,
    )
    session.add(user)
    session.flush()
    return _view(user)


def authenticate(session: Session, *, email: str, password: str) -> tuple[SignedIn, int] | None:
    """The user and their session epoch, or ``None``. Records the login."""
    user = session.execute(select(User).where(User.email == _normalise(email))).scalar_one_or_none()
    if user is None:
        verify_password(password, _DECOY_HASH)
        return None
    if not verify_password(password, user.password_hash) or user.disabled_at is not None:
        return None
    user.last_login_at = datetime.now(UTC)
    return _view(user), user.session_epoch


def signed_in(session: Session, user_id: uuid.UUID, epoch: int) -> SignedIn | None:
    """The user a cookie names, if the account is live and the cookie current."""
    user = session.get(User, user_id)
    if user is None or user.disabled_at is not None or user.session_epoch != epoch:
        return None
    return _view(user)


def _by_email(session: Session, email: str) -> User:
    user = session.execute(select(User).where(User.email == _normalise(email))).scalar_one_or_none()
    if user is None:
        raise CrosError("No account with that e-mail.", email=email)
    return user


def set_password(session: Session, *, email: str, password: str) -> None:
    """New password, and every existing login of that person ends."""
    _check_password(password)
    user = _by_email(session, email)
    user.password_hash = hash_password(password)
    user.session_epoch += 1


def set_disabled(session: Session, *, email: str, disabled: bool) -> None:
    user = _by_email(session, email)
    user.disabled_at = datetime.now(UTC) if disabled else None
    user.session_epoch += 1


def listing(session: Session) -> list[tuple[SignedIn, datetime | None, bool]]:
    """Every account, oldest first: who, last login, disabled."""
    rows = session.execute(select(User).order_by(User.created_at)).scalars().all()
    return [(_view(user), user.last_login_at, user.disabled_at is not None) for user in rows]
