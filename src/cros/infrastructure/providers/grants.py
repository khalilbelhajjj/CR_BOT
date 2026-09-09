"""Where a platform grant comes from, and in what order.

Two places hold credentials now, and the order between them is the whole of
this module:

1. **``account_credentials``**, encrypted with the key in the environment. One
   row per account per provider, so two YouTube channels are two grants.
2. **``.env``**, in plaintext, one grant per provider for the whole process.

The database is read first. That is not a preference, it is what makes the
migration safe in both directions: an install that has imported nothing keeps
working exactly as it did, and an install that has imported can blank the
plaintext values without anything noticing.

**Why the environment is kept at all.** The very first grant has to arrive
before there is a database row to hold it - ``cros.cli.youtube --authorize``
prints a refresh token and the operator pastes it somewhere. Removing the env
path would make the bootstrap require the thing it is bootstrapping. It is a
seed, and ``cros.cli.credentials --import`` is how a seed becomes a row.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy.orm import Session

from cros.core.config import Settings, get_settings
from cros.core.errors import ConfigurationError, CrosError
from cros.core.logging import get_logger
from cros.infrastructure.postgres.credentials import credential_store
from cros.infrastructure.postgres.models import Account

logger = get_logger(__name__)

#: Provider keys in ``account_credentials``. Named here rather than spelled at
#: each call site: a typo in one of them reads as "no credential on file" and
#: falls silently back to the environment, which is the failure this whole
#: module is arranged to make impossible.
GOOGLE_PROVIDER = "google-oauth"

#: Instagram's payload is a long-lived access token plus the id of the account
#: it posts as. Both, because a token cannot say which account it opens and
#: CROS must never guess that.
INSTAGRAM_PROVIDER = "instagram-token"

#: TikTok's is an OAuth triple like Google's, but its refresh token **rotates**
#: on every refresh - which is precisely why storing it in a row rather than in
#: ``.env`` matters here more than anywhere else: a rotated token can be
#: written back, and a line in a file cannot.
TIKTOK_PROVIDER = "tiktok-oauth"


@dataclass(frozen=True, slots=True)
class AccountGrant:
    """One account's credential for one provider, decrypted.

    Deliberately untyped in its ``payload``, like :class:`StoredGrant`: the
    adapter that uses a credential already knows its shape, and a second place
    that knows it is a second place to update when it changes.
    """

    account_id: uuid.UUID
    handle: str
    payload: dict[str, object]


def account_grants(session: Session, platform: str, provider: str) -> list[AccountGrant]:
    """Every usable credential on a platform, one per account.

    **The call that makes more than one account possible.** Everything above
    this line resolves *a* grant for a platform, which was the right shape while
    one token served a process. With several accounts linked, the question is
    not "which token do we have" but "which token belongs to this account", and
    only the credential store can answer it - ``.env`` holds one value per
    platform by construction.

    A row that will not decrypt is logged and skipped rather than raised: one
    account whose credential was written under a rotated key must not stop the
    others being wired, and it is visible in
    ``cros.cli.credentials --status`` where it can be fixed.
    """
    grants: list[AccountGrant] = []
    for stored in credential_store.for_platform(session, platform, provider):
        if not stored.is_usable or not stored.payload:
            continue
        account = session.get(Account, stored.account_id)
        grants.append(
            AccountGrant(
                account_id=stored.account_id,
                handle=str(getattr(account, "handle", "") or ""),
                payload=stored.payload,
            )
        )
    return grants


@dataclass(frozen=True, slots=True)
class Grant:
    """A Google OAuth grant, and where it was found.

    ``source`` exists so a log line and a CLI can say *which* of the two places
    answered. An operator who has imported their credentials and still sees
    ``env`` has an import that did not take, and without this the only symptom
    would be that blanking ``.env`` broke publishing.
    """

    client_id: str
    client_secret: str
    refresh_token: str
    source: str
    account_id: uuid.UUID | None = None

    def as_tuple(self) -> tuple[str, str, str]:
        return (self.client_id, self.client_secret, self.refresh_token)


def google_grant(
    session: Session | None,
    *,
    settings: Settings | None = None,
    account_id: uuid.UUID | None = None,
    purpose: str = "youtube",
) -> Grant | None:
    """The Google grant to use, database first, environment second.

    ``session`` may be ``None`` for a caller that has no database - the CLI
    that runs the OAuth flow, a test - and then only the environment is
    consulted. That is a narrower answer, not a wrong one.

    ``purpose`` picks which environment block seeds the fallback, because Drive
    and YouTube are configured separately even though one consent covers both
    on this deployment. It has no effect on the database path: a stored grant
    is a stored grant.
    """
    resolved = settings or get_settings()

    if session is not None and account_id is not None:
        stored = _from_store(session, account_id)
        if stored is not None:
            return stored

    if session is not None and account_id is None:
        # No account named: take the first usable one on the platform. This is
        # the shape every caller had before credentials were per-account, and
        # keeping it means the publisher registry can move to per-account
        # without every caller moving on the same day.
        for grant in _all_for(session, "youtube" if purpose == "youtube" else "drive"):
            return grant

    env = _from_env(resolved, purpose)
    if env is not None:
        logger.debug("grant.from_environment", purpose=purpose)
    return env


def _from_store(session: Session, account_id: uuid.UUID) -> Grant | None:
    try:
        stored = credential_store.get(session, account_id, GOOGLE_PROVIDER)
    except CrosError as exc:
        # A row that will not decrypt is not "no credential". Falling through
        # to the environment here would publish as whichever channel the env
        # names while the audit trail names this account - the exact mismatch
        # `_require_credential_matches` exists to refuse at upload time.
        logger.error("grant.undecryptable", account_id=str(account_id), error=str(exc))
        raise
    if stored is None or not stored.is_usable:
        return None
    return _grant_from(stored.payload, source="database", account_id=account_id)


def _all_for(session: Session, platform: str) -> list[Grant]:
    stored = credential_store.for_platform(session, platform, GOOGLE_PROVIDER)
    grants = []
    for entry in stored:
        grant = _grant_from(entry.payload, source="database", account_id=entry.account_id)
        if grant is not None:
            grants.append(grant)
    return grants


def _grant_from(
    payload: dict[str, object], *, source: str, account_id: uuid.UUID | None
) -> Grant | None:
    client_id = str(payload.get("client_id") or "")
    client_secret = str(payload.get("client_secret") or "")
    refresh_token = str(payload.get("refresh_token") or "")
    if not (client_id and client_secret and refresh_token):
        logger.warning(
            "grant.incomplete",
            source=source,
            account_id=str(account_id) if account_id else None,
            have=sorted(
                k for k in ("client_id", "client_secret", "refresh_token") if payload.get(k)
            ),
        )
        return None
    return Grant(
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=refresh_token,
        source=source,
        account_id=account_id,
    )


def _from_env(settings: Settings, purpose: str) -> Grant | None:
    if purpose == "drive":
        try:
            client_id, secret, refresh = settings.require_drive_grant()
        except ConfigurationError:
            return None
        return Grant(client_id, secret, refresh, source="env")

    grant = settings.youtube_grant()
    if grant is None:
        return None
    return Grant(*grant, source="env")


__all__ = ["GOOGLE_PROVIDER", "Grant", "google_grant"]
