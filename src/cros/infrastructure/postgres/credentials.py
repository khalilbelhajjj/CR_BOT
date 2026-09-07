"""Platform credentials, encrypted, in the database rather than in a file.

``CredentialCipher`` and the ``account_credentials`` table were both written at
M0 for assessment finding S7 and then wired to **nothing** for a year: every
real token lived in plaintext in ``.env``, and the encryption-at-rest control
existed in the repository and protected nothing. This is the wiring, and it is
the prerequisite for running on a host the operator does not physically own.

Two things it changes beyond the obvious.

**A stolen dump stops being a set of live account keys.** The Fernet key lives
only in the environment, so a database file - a backup synced to a cloud
folder, a dump restored onto a laptop for debugging - hands over ciphertext.
``key_fingerprint`` is stored beside each row so a rotation can find what is
still on the old key instead of discovering it one decryption failure at a
time.

**Publishing stops being limited to one channel per platform.** The refresh
token was a *process* setting (``CROS_YOUTUBE_REFRESH_TOKEN``), so however many
channels the accounts table held, only the one the environment named could be
published to automatically. A credential per account is what the rest of the
system - eligibility, capacity, ``rate_limit_state``, the per-account risk
context - has assumed all along.

**The environment still works, and is read second.** An install that has not
imported anything keeps behaving exactly as before; see
:func:`cros.infrastructure.providers.wiring.grant_for`. Migration is
``python -m cros.cli.credentials --import``, and nothing breaks on the day it
has not been run.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.clock import Clock, SystemClock
from cros.core.domain.enums import CredentialState
from cros.core.errors import CrosError
from cros.core.logging import get_logger
from cros.infrastructure.postgres.models import Account, AccountCredential
from cros.infrastructure.security.crypto import CredentialCipher

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class StoredGrant:
    """One decrypted credential, and what is known about it without decrypting.

    ``payload`` is whatever the provider needs - for Google that is a client id,
    a client secret and a refresh token. Deliberately untyped: a second place
    that knows the shape of a Google grant is a second place to update when it
    changes, and the adapter that uses it already knows.
    """

    account_id: uuid.UUID
    provider: str
    payload: dict[str, Any]
    state: CredentialState
    expires_at: datetime | None
    key_fingerprint: str

    @property
    def is_usable(self) -> bool:
        return self.state is CredentialState.ACTIVE


class CredentialStore:
    """Reads and writes ``account_credentials``, encrypting on the way in."""

    def __init__(self, cipher: CredentialCipher | None = None, clock: Clock | None = None) -> None:
        # Built lazily: constructing a cipher requires the key, and a process
        # that never touches credentials - a renderer, a test - must still
        # start on a machine that has none.
        self._cipher = cipher
        self._clock = clock or SystemClock()

    def _cipher_or_build(self) -> CredentialCipher:
        if self._cipher is None:
            self._cipher = CredentialCipher()
        return self._cipher

    # --- Writing ------------------------------------------------------------

    def put(
        self,
        session: Session,
        account_id: uuid.UUID,
        provider: str,
        payload: dict[str, Any],
        *,
        state: CredentialState = CredentialState.ACTIVE,
        expires_at: datetime | None = None,
        scopes: dict[str, Any] | None = None,
    ) -> StoredGrant:
        """Store a credential for one account and provider, replacing any prior.

        Replacing rather than appending, and the unique constraint says so: an
        account has one live credential per provider, and keeping the old
        ciphertext beside the new one would mean a revoked token sitting in the
        database with nothing marking which is which.
        """
        if not payload:
            raise CrosError(
                "refusing to store an empty credential",
                provider=provider,
                remediation="pass the fields the provider needs, or delete the row",
            )
        cipher = self._cipher_or_build()
        now = self._clock.now()
        row = session.execute(
            select(AccountCredential).where(
                AccountCredential.account_id == account_id,
                AccountCredential.provider == provider,
            )
        ).scalar_one_or_none()

        if row is None:
            row = AccountCredential(account_id=account_id, provider=provider)
            session.add(row)

        row.encrypted_payload = cipher.encrypt(payload)
        row.key_fingerprint = cipher.fingerprint
        row.state = state.value
        row.expires_at = expires_at
        row.refreshed_at = now
        row.scopes = scopes or {}
        session.flush()

        # The payload is never logged, and neither is its length: a length is a
        # weak oracle and there is no reason to emit one.
        logger.info(
            "credential.stored",
            account_id=str(account_id),
            provider=provider,
            state=state.value,
            key_fingerprint=cipher.fingerprint,
        )
        return StoredGrant(
            account_id=account_id,
            provider=provider,
            payload=payload,
            state=state,
            expires_at=expires_at,
            key_fingerprint=cipher.fingerprint,
        )

    def mark(
        self, session: Session, account_id: uuid.UUID, provider: str, state: CredentialState
    ) -> None:
        """Record that a credential stopped working, without touching the bytes.

        Kept rather than deleted. A token the platform revoked is a fact worth
        having on file when the operator is working out whether they revoked it
        or somebody else did.
        """
        row = self._row(session, account_id, provider)
        if row is None:
            return
        row.state = state.value
        session.flush()
        logger.info(
            "credential.state_changed",
            account_id=str(account_id),
            provider=provider,
            state=state.value,
        )

    # --- Reading ------------------------------------------------------------

    def get(
        self, session: Session, account_id: uuid.UUID, provider: str
    ) -> StoredGrant | None:
        """One account's credential for a provider, decrypted.

        Returns ``None`` when there is no row. Raises when there is a row that
        will not decrypt, because that is a different situation entirely: the
        key changed, or the ciphertext was tampered with, and treating it as
        "no credential" would silently fall back to the environment and publish
        as the wrong channel.
        """
        row = self._row(session, account_id, provider)
        if row is None:
            return None
        return self._decrypt(row)

    def for_platform(self, session: Session, platform: str, provider: str) -> list[StoredGrant]:
        """Every usable credential for a platform, one per account.

        This is what makes more than one channel publishable: the caller asks
        "which YouTube channels can CROS post to" and gets an answer per
        account rather than one process-wide token.
        """
        rows = session.execute(
            select(AccountCredential)
            .join(Account, Account.id == AccountCredential.account_id)
            .where(
                Account.platform == platform,
                AccountCredential.provider == provider,
                AccountCredential.state == CredentialState.ACTIVE.value,
            )
        ).scalars()
        return [self._decrypt(row) for row in rows]

    def fingerprints(self, session: Session) -> dict[str, int]:
        """How many rows sit under each key, for a rotation to work from.

        The whole point of storing the fingerprint: after a key change this
        says how much is left on the old one, instead of the operator finding
        out one failed decryption at a time.
        """
        counts: dict[str, int] = {}
        for (fingerprint,) in session.execute(select(AccountCredential.key_fingerprint)).all():
            counts[str(fingerprint)] = counts.get(str(fingerprint), 0) + 1
        return counts

    # --- Internals ----------------------------------------------------------

    def _row(
        self, session: Session, account_id: uuid.UUID, provider: str
    ) -> AccountCredential | None:
        return session.execute(
            select(AccountCredential).where(
                AccountCredential.account_id == account_id,
                AccountCredential.provider == provider,
            )
        ).scalar_one_or_none()

    def _decrypt(self, row: AccountCredential) -> StoredGrant:
        payload = self._cipher_or_build().decrypt(row.encrypted_payload)
        return StoredGrant(
            account_id=row.account_id,
            provider=row.provider,
            payload=payload,
            state=CredentialState(row.state),
            expires_at=row.expires_at,
            key_fingerprint=row.key_fingerprint,
        )


credential_store = CredentialStore()
