"""Password hashing (argon2id) and policy.

Each argon2 call uses ~64 MiB and tens of milliseconds, so the number of
concurrent hashes is capped (HashingBusy -> HTTP 503) to keep unauthenticated
traffic from exhausting memory or CPU.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

# argon2id with the library's RFC 9106 defaults; parameters are stored in each hash,
# so raising them later only needs needs_rehash() at the next login.
_hasher = PasswordHasher()

MIN_LENGTH = 12
MAX_LENGTH = 128  # bounds hashing cost per request

_SLOTS = threading.BoundedSemaphore(max(1, min(4, os.cpu_count() or 1)))
_SLOT_WAIT_SECONDS = 3.0

_COMMON = {
    "password1234", "password12345", "123456789012", "1234567890123", "qwertyuiopas",
    "qwerty123456", "haslo1234567", "haslo123456!", "zaq12wsxcde3", "iloveyou1234",
    "administrator", "abcdefghijkl", "aaaaaaaaaaaa", "polska123456",
}

_DUMMY_HASH = _hasher.hash("timing-equalizer: not a real password")


class HashingBusy(Exception):
    """Too many password hashes in progress; the caller should retry shortly."""


@contextmanager
def _slot() -> Iterator[None]:
    if not _SLOTS.acquire(timeout=_SLOT_WAIT_SECONDS):
        raise HashingBusy()
    try:
        yield
    finally:
        _SLOTS.release()


def password_problems(password: str, email: str = "") -> list[str]:
    problems: list[str] = []
    if len(password) < MIN_LENGTH:
        problems.append(f"Hasło musi mieć co najmniej {MIN_LENGTH} znaków.")
    if len(password) > MAX_LENGTH:
        problems.append(f"Hasło może mieć najwyżej {MAX_LENGTH} znaków.")
    lowered = password.lower()
    if lowered in _COMMON or len(set(password)) < 5:
        problems.append("Hasło jest zbyt proste.")
    local = email.split("@", 1)[0].lower()
    if len(local) >= 4 and local in lowered:
        problems.append("Hasło nie może zawierać nazwy z adresu e-mail.")
    return problems


def hash_password(password: str) -> str:
    with _slot():
        return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    if len(password) > MAX_LENGTH:
        burn_time(password)  # same cost as a real check: no timing oracle
        return False
    with _slot():
        try:
            return _hasher.verify(password_hash, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False


def needs_rehash(password_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


def burn_time(password: str) -> None:
    """Spend as long as a real check, so unknown e-mails are not revealed by timing."""
    with _slot():
        try:
            _hasher.verify(_DUMMY_HASH, password[:MAX_LENGTH])
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            pass
