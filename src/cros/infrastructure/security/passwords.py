"""Password hashing for dashboard logins.

scrypt from the standard library rather than a dependency: it is a memory-hard
KDF, ``hashlib`` has carried it since 3.6, and the only thing a library would
add here is a format. The format is spelled out instead, with every parameter
stored beside the hash, so raising the cost later re-hashes nobody and breaks
nobody: an old hash still says how it was made.

    scrypt$<n>$<r>$<p>$<salt b64>$<key b64>
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from typing import Final

_SCHEME: Final = "scrypt"
# 2**14 x 8 is 16 MB and ~50 ms a check: slow enough to make a stolen table
# expensive, fast enough that a login does not feel it.
_N: Final = 2**14
_R: Final = 8
_P: Final = 1
_KEY_BYTES: Final = 32
_SALT_BYTES: Final = 16
_MAX_MEMORY: Final = 64 * 1024 * 1024

#: Long rather than clever. A rule about digits and symbols makes people write
#: ``Password1!``; a length floor is the rule that actually costs an attacker.
MIN_PASSWORD_LENGTH: Final = 12


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text.encode("ascii"), validate=True)


def hash_password(password: str) -> str:
    """A self-describing hash of ``password`` with a fresh salt."""
    salt = secrets.token_bytes(_SALT_BYTES)
    key = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_N,
        r=_R,
        p=_P,
        dklen=_KEY_BYTES,
        maxmem=_MAX_MEMORY,
    )
    return f"{_SCHEME}${_N}${_R}${_P}${_b64(salt)}${_b64(key)}"


def verify_password(password: str, stored: str) -> bool:
    """True when ``password`` produces ``stored``.

    False, never an exception, for anything malformed: a corrupted row is a
    login that fails, not a page that crashes and says why.
    """
    try:
        scheme, n, r, p, salt, key = stored.split("$")
        if scheme != _SCHEME:
            return False
        expected = _unb64(key)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=_unb64(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
            maxmem=_MAX_MEMORY,
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)
