"""The two primitives under the dashboard's sign-in: password hashes and the
signed session cookie. No database: both are pure functions."""

from __future__ import annotations

import uuid

from cros.infrastructure.security.passwords import hash_password, verify_password
from cros.infrastructure.security.sessions import issue_session, read_session

SECRET = b"a test secret that is long enough to be a real one"
NOW = 1_800_000_000


def test_a_password_verifies_against_its_own_hash_and_nothing_else() -> None:
    stored = hash_password("correct horse battery")
    assert verify_password("correct horse battery", stored)
    assert not verify_password("correct horse batterY", stored)


def test_the_same_password_hashes_differently_each_time() -> None:
    # A fresh salt per hash: two people with one password are two rows.
    assert hash_password("same password here") != hash_password("same password here")


def test_the_hash_says_how_it_was_made() -> None:
    scheme, n, r, p, _salt, _key = hash_password("anything long").split("$")
    assert (scheme, n, r, p) == ("scrypt", str(2**14), "8", "1")


def test_a_malformed_hash_is_a_failed_login_not_a_crash() -> None:
    for stored in ("", "plain", "bcrypt$1$2$3$4$5", "scrypt$x$8$1$AA==$AA==", "scrypt$1$2$3$!!$!!"):
        assert not verify_password("whatever", stored)


def test_a_session_round_trips() -> None:
    user = uuid.uuid4()
    token = issue_session(user, 3, secret=SECRET, now=NOW, max_age_seconds=60)
    claim = read_session(token, secret=SECRET, now=NOW + 59)
    assert claim is not None
    assert (claim.user_id, claim.epoch, claim.expires_at) == (user, 3, NOW + 60)


def test_an_expired_session_is_refused() -> None:
    token = issue_session(uuid.uuid4(), 0, secret=SECRET, now=NOW, max_age_seconds=60)
    assert read_session(token, secret=SECRET, now=NOW + 60) is None


def test_a_session_signed_with_another_secret_is_refused() -> None:
    token = issue_session(
        uuid.uuid4(), 0, secret=b"another secret entirely", now=NOW, max_age_seconds=60
    )
    assert read_session(token, secret=SECRET, now=NOW) is None


def test_editing_any_part_of_a_session_breaks_it() -> None:
    user = uuid.uuid4()
    token = issue_session(user, 0, secret=SECRET, now=NOW, max_age_seconds=60)
    _user, epoch, expires, signature = token.split(".")
    for forged in (
        f"{uuid.uuid4()}.{epoch}.{expires}.{signature}",  # somebody else
        f"{user}.{int(epoch) + 1}.{expires}.{signature}",  # a revoked epoch made current
        f"{user}.{epoch}.{int(expires) + 10**6}.{signature}",  # a longer life
    ):
        assert read_session(forged, secret=SECRET, now=NOW) is None


def test_garbage_is_not_a_session() -> None:
    for token in ("", "a.b.c", "a.b.c.d", "....", "é.é.é.é"):
        assert read_session(token, secret=SECRET, now=NOW) is None
