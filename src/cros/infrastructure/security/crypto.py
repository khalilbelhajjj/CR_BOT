"""Credential encryption at rest (SPEC 39, assessment finding S7).

Platform OAuth tokens are encrypted application-side with Fernet
(AES-128-CBC + HMAC-SHA256) before they touch a column. The key lives only in
the environment, never in the database, so a stolen backup file - or a dump
restored onto a laptop for debugging - does not hand over live account access.

``key_fingerprint`` is stored alongside each ciphertext. When the key is
rotated, that is what identifies which rows are still on the old key instead of
discovering it one decryption failure at a time.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from cros.core.config import Settings, get_settings
from cros.core.errors import ConfigurationError, CrosError


def key_fingerprint(key: str) -> str:
    """Short, non-reversible identifier for a key.

    A SHA-256 prefix: enough to tell two keys apart, useless for recovering
    either.
    """
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


class CredentialCipher:
    """Encrypts and decrypts credential payloads."""

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._key = self._settings.require_credential_encryption_key()
        try:
            self._fernet = Fernet(self._key.encode("utf-8"))
        except (ValueError, TypeError) as exc:
            raise ConfigurationError(
                "CROS_CREDENTIAL_ENCRYPTION_KEY is not a valid Fernet key",
                remediation=(
                    'python -c "from cryptography.fernet import Fernet; '
                    'print(Fernet.generate_key().decode())"'
                ),
            ) from exc
        self.fingerprint = key_fingerprint(self._key)

    def encrypt(self, payload: dict[str, Any]) -> bytes:
        serialised = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return self._fernet.encrypt(serialised.encode("utf-8"))

    def decrypt(self, ciphertext: bytes) -> dict[str, Any]:
        """Decrypt a payload.

        Raises:
            CrosError: the ciphertext does not authenticate. The message
                deliberately carries no plaintext and no key material.
        """
        try:
            plaintext = self._fernet.decrypt(ciphertext)
        except InvalidToken as exc:
            raise CrosError(
                "Credential decryption failed; wrong key or tampered ciphertext",
                key_fingerprint=self.fingerprint,
            ) from exc
        decoded: dict[str, Any] = json.loads(plaintext.decode("utf-8"))
        return decoded
