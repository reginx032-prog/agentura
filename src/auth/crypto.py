"""Encryption of stored secrets (OAuth tokens, API keys) with key rotation.

Rotation: put a new key FIRST in APP_ENCRYPTION_KEYS (keep the old ones),
restart, run `python -m auth.rekey`, then remove the old keys.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from typing import TYPE_CHECKING, Any

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

if TYPE_CHECKING:
    from webapi.config import Settings

log = logging.getLogger(__name__)


class SecretError(Exception):
    """A secret cannot be encrypted/decrypted (bad key, tampering, wrong owner)."""


class SecretBox:
    """Fernet (AES-128-CBC + HMAC-SHA256) with MultiFernet key rotation.

    Every ciphertext also binds its purpose and owner inside the authenticated
    payload, so a token copied into another user's row or another field does
    not decrypt there.
    """

    def __init__(self, keys: list[str]) -> None:
        if not keys:
            raise SecretError("no encryption keys configured")
        try:
            self._fernets = [Fernet(k.encode() if isinstance(k, str) else k) for k in keys]
        except (ValueError, TypeError):
            raise SecretError("invalid encryption key (expected a Fernet key)") from None
        self._fernet = MultiFernet(self._fernets)
        self._primary = keys[0].encode() if isinstance(keys[0], str) else keys[0]

    @staticmethod
    def generate_key() -> str:
        return Fernet.generate_key().decode()

    @classmethod
    def from_settings(cls, settings: "Settings") -> "SecretBox":
        if settings.encryption_keys:
            return cls(settings.encryption_keys)
        if settings.is_production or not settings.is_local:
            raise SecretError("APP_ENCRYPTION_KEYS is required outside local development")
        return cls([_dev_key(settings)])

    def derive_key(self, purpose: str) -> bytes:
        """A separate key for non-encryption uses (e.g. signing device cookies)."""
        return hashlib.sha256(b"agent-platform:" + purpose.encode() + b":" + self._primary).digest()

    def encrypt_json(self, data: Any, *, purpose: str, owner: str) -> str:
        payload = json.dumps({"p": purpose, "o": owner, "d": data}, ensure_ascii=False, separators=(",", ":"))
        return self._fernet.encrypt(payload.encode()).decode()

    def decrypt_json(self, token: str, *, purpose: str, owner: str) -> Any:
        try:
            payload = json.loads(self._fernet.decrypt(token.encode()))
        except (InvalidToken, ValueError, TypeError):
            raise SecretError("cannot decrypt secret") from None
        if not isinstance(payload, dict) or payload.get("p") != purpose or payload.get("o") != owner:
            raise SecretError("secret bound to a different owner or purpose")
        return payload.get("d")

    def rotate(self, token: str) -> str:
        """Re-encrypt with the current primary key (after adding a new key first)."""
        try:
            return self._fernet.rotate(token.encode()).decode()
        except InvalidToken:
            raise SecretError("cannot decrypt secret") from None

    def can_open(self, token: str) -> bool:
        """True when any configured key opens this ciphertext (purpose/owner not checked)."""
        try:
            self._fernet.decrypt(token.encode())
            return True
        except (InvalidToken, ValueError, TypeError):
            return False


def _dev_key(settings: "Settings") -> str:
    """Local development key in data/, created atomically on first start."""
    path = settings.dev_key_file
    path.parent.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        for _ in range(20):  # another worker may be writing it right now
            existing = path.read_text(encoding="ascii").strip()
            if existing:
                return existing
            time.sleep(0.05)
        raise SecretError(f"{path} is empty") from None
    with os.fdopen(fd, "wb") as f:
        f.write(key)
    # On Windows, 0o600 has no effect: protect the folder with NTFS permissions.
    log.warning("Generated a development encryption key at %s. Set APP_ENCRYPTION_KEYS outside local development.", path)
    return key.decode()
