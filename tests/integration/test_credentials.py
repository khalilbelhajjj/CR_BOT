"""Platform credentials, encrypted, against a real database.

``CredentialCipher`` and ``account_credentials`` shipped at M0 and were wired to
nothing for a year: every real token lived in plaintext in ``.env``, so the
encryption-at-rest control existed in the repository and protected nothing.
These are the tests that make "wired" mean something, and each one names a
property that has to survive a move onto a host the operator does not own.

The one that matters most is :meth:`TestReadOrder.test_the_database_wins`. A
fallback that silently preferred the environment would produce a system that
looks migrated, keeps working while the plaintext is there, and breaks the day
somebody deletes it - which is the worst possible time to find out.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from cros.core.domain.enums import CredentialState
from cros.core.errors import CrosError
from cros.infrastructure.postgres.credentials import CredentialStore
from cros.infrastructure.postgres.models import Account, AccountCredential
from cros.infrastructure.providers.grants import GOOGLE_PROVIDER, google_grant
from cros.infrastructure.security.crypto import CredentialCipher

pytestmark = pytest.mark.integration

#: Two valid Fernet keys, so a rotation can be exercised.
KEY_A = "9wYSm7mHNU8dqR-mQ2mZ2wR7l3mB2cE4vN6yT1sK0pQ="
KEY_B = "Zk3nB8xW2sQ7pL4mV9cT1yR6dH0gJ5fA3uN8eK2oI7M="


def _cipher(key: str) -> CredentialCipher:
    """A cipher on a named key, without touching process settings."""
    from cros.core.config import Settings

    settings = Settings(credential_encryption_key=key)  # type: ignore[call-arg]
    return CredentialCipher(settings)


def _account(session: Session, platform: str = "youtube") -> uuid.UUID:
    row = Account(
        platform=platform,
        handle=f"@c{uuid.uuid4().hex[:8]}",
        health="HEALTHY",
    )
    session.add(row)
    session.flush()
    return row.id


GRANT = {
    "client_id": "123.apps.googleusercontent.com",
    "client_secret": "GOCSPX-secret-value",
    "refresh_token": "1//refresh-token-value",
}


class TestWhatReachesTheColumn:
    def test_the_secret_is_not_in_the_row(self, db_session: Session) -> None:
        """The whole claim of encryption at rest, stated as a test: a dump of
        this table hands over ciphertext, not live account access."""
        store = CredentialStore(cipher=_cipher(KEY_A))
        account_id = _account(db_session)

        store.put(db_session, account_id, GOOGLE_PROVIDER, GRANT)

        row = db_session.execute(
            select(AccountCredential).where(AccountCredential.account_id == account_id)
        ).scalar_one()
        blob = bytes(row.encrypted_payload)

        assert b"1//refresh-token-value" not in blob
        assert b"GOCSPX-secret-value" not in blob

    def test_it_comes_back_out_intact(self, db_session: Session) -> None:
        store = CredentialStore(cipher=_cipher(KEY_A))
        account_id = _account(db_session)
        store.put(db_session, account_id, GOOGLE_PROVIDER, GRANT)

        stored = store.get(db_session, account_id, GOOGLE_PROVIDER)

        assert stored is not None
        assert stored.payload == GRANT
        assert stored.is_usable

    def test_an_empty_payload_is_refused(self, db_session: Session) -> None:
        """A row that decrypts to nothing is worse than no row: it satisfies
        "is there a credential" and fails at upload."""
        store = CredentialStore(cipher=_cipher(KEY_A))
        account_id = _account(db_session)

        with pytest.raises(CrosError):
            store.put(db_session, account_id, GOOGLE_PROVIDER, {})

    def test_storing_twice_replaces_rather_than_accumulates(
        self, db_session: Session
    ) -> None:
        """An account has one live credential per provider. Keeping the old
        ciphertext beside the new one leaves a revoked token in the database
        with nothing marking which is which."""
        store = CredentialStore(cipher=_cipher(KEY_A))
        account_id = _account(db_session)

        store.put(db_session, account_id, GOOGLE_PROVIDER, GRANT)
        store.put(db_session, account_id, GOOGLE_PROVIDER, {**GRANT, "refresh_token": "1//newer"})

        rows = list(
            db_session.execute(
                select(AccountCredential).where(AccountCredential.account_id == account_id)
            ).scalars()
        )
        stored = store.get(db_session, account_id, GOOGLE_PROVIDER)

        assert len(rows) == 1
        assert stored is not None
        assert stored.payload["refresh_token"] == "1//newer"


class TestKeyRotation:
    def test_the_wrong_key_raises_rather_than_returning_nothing(
        self, db_session: Session
    ) -> None:
        """The distinction the fallback depends on. "No credential" means read
        the environment; "will not decrypt" must not, because publishing under
        whichever channel .env names while a row says another is the exact
        mismatch the upload guard exists to refuse."""
        account_id = _account(db_session)
        CredentialStore(cipher=_cipher(KEY_A)).put(
            db_session, account_id, GOOGLE_PROVIDER, GRANT
        )

        with pytest.raises(CrosError):
            CredentialStore(cipher=_cipher(KEY_B)).get(db_session, account_id, GOOGLE_PROVIDER)

    def test_the_fingerprint_says_what_is_still_on_the_old_key(
        self, db_session: Session
    ) -> None:
        """Why the column exists: after a key change this answers "how much is
        left" instead of the operator finding out one failure at a time."""
        store_a = CredentialStore(cipher=_cipher(KEY_A))
        store_b = CredentialStore(cipher=_cipher(KEY_B))
        store_a.put(db_session, _account(db_session), GOOGLE_PROVIDER, GRANT)
        store_a.put(db_session, _account(db_session), GOOGLE_PROVIDER, GRANT)
        store_b.put(db_session, _account(db_session), GOOGLE_PROVIDER, GRANT)

        counts = store_a.fingerprints(db_session)

        assert counts[_cipher(KEY_A).fingerprint] >= 2
        assert counts[_cipher(KEY_B).fingerprint] >= 1


class TestMoreThanOneChannel:
    def test_each_account_carries_its_own_grant(self, db_session: Session) -> None:
        """The capability the environment could not express. However many
        channels the accounts table held, one process-wide refresh token meant
        one publishable channel - while eligibility, capacity and the rate
        limiter all assumed several."""
        store = CredentialStore(cipher=_cipher(KEY_A))
        first = _account(db_session)
        second = _account(db_session)
        store.put(db_session, first, GOOGLE_PROVIDER, GRANT)
        store.put(db_session, second, GOOGLE_PROVIDER, {**GRANT, "refresh_token": "1//second"})

        grants = store.for_platform(db_session, "youtube", GOOGLE_PROVIDER)
        by_account = {g.account_id: g.payload["refresh_token"] for g in grants}

        assert by_account[first] == "1//refresh-token-value"
        assert by_account[second] == "1//second"

    def test_a_revoked_credential_is_kept_and_not_offered(
        self, db_session: Session
    ) -> None:
        """Kept, because whether the operator revoked it or the platform did is
        worth being able to answer later. Not offered, because it does not
        work."""
        store = CredentialStore(cipher=_cipher(KEY_A))
        account_id = _account(db_session)
        store.put(db_session, account_id, GOOGLE_PROVIDER, GRANT)

        store.mark(db_session, account_id, GOOGLE_PROVIDER, CredentialState.REVOKED)

        offered = store.for_platform(db_session, "youtube", GOOGLE_PROVIDER)
        stored = store.get(db_session, account_id, GOOGLE_PROVIDER)

        assert account_id not in {g.account_id for g in offered}
        assert stored is not None
        assert stored.state is CredentialState.REVOKED
        assert stored.payload == GRANT


class TestReadOrder:
    """Database first, environment second - and the environment still works."""

    def test_the_database_wins(self, db_session: Session, monkeypatch) -> None:
        """A resolver that silently preferred the environment would produce an
        install that looks migrated, keeps working while the plaintext is
        there, and breaks the day somebody deletes it."""
        from cros.core.config import Settings
        from cros.infrastructure.providers import grants as grants_module

        # Patched on ``grants``, not on ``credentials``. ``grants`` binds the
        # singleton by name at import time, so replacing it in the module that
        # *defines* it changes nothing for the module that *uses* it - and the
        # test would then exercise the process-wide store, fail on a missing
        # key, and look like a bug in the code under test.
        cipher = _cipher(KEY_A)
        monkeypatch.setattr(grants_module, "credential_store", CredentialStore(cipher=cipher))

        account_id = _account(db_session)
        CredentialStore(cipher=cipher).put(
            db_session, account_id, GOOGLE_PROVIDER, {**GRANT, "refresh_token": "1//from-database"}
        )

        settings = Settings(  # type: ignore[call-arg]
            youtube_client_id="env-id",
            youtube_client_secret="env-secret",
            youtube_refresh_token="1//from-environment",
            credential_encryption_key=KEY_A,
        )
        grant = google_grant(db_session, settings=settings, account_id=account_id)

        assert grant is not None
        assert grant.source == "database"
        assert grant.refresh_token == "1//from-database"

    def test_the_environment_answers_when_nothing_is_stored(self, db_session: Session) -> None:
        """The bootstrap has to keep working: the first grant arrives before
        there is a row to hold it."""
        from cros.core.config import Settings

        settings = Settings(  # type: ignore[call-arg]
            youtube_client_id="env-id",
            youtube_client_secret="env-secret",
            youtube_refresh_token="1//from-environment",
            credential_encryption_key=KEY_A,
        )
        grant = google_grant(db_session, settings=settings, account_id=uuid.uuid4())

        assert grant is not None
        assert grant.source == "env"
        assert grant.refresh_token == "1//from-environment"

    def test_neither_place_is_an_answer_of_its_own(self) -> None:
        """No grant anywhere is not an error: YouTube stays assisted, which is
        a configuration rather than a fault."""
        from cros.core.config import Settings

        settings = Settings(credential_encryption_key=KEY_A)  # type: ignore[call-arg]

        assert google_grant(None, settings=settings) is None
