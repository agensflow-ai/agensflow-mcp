"""API key issuance + verification (Stage 1 auth).

API keys are issued on demand: any unauthenticated request to /route
gets a freshly-minted key returned in the response header.

Keys are stored hashed (argon2id) in the users table. The plaintext key
only leaves the server once at issuance time.
"""

from __future__ import annotations

import hashlib
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError

from agensflow_mcp.config import get_settings

_hasher = PasswordHasher()


def lookup_hash(plaintext_key: str) -> str:
    """Deterministic SHA-256 of the key, hex-encoded.

    Used as an indexed equality lookup column in `users.api_key_lookup`,
    so verification doesn't have to scan every row. Argon2 (slow + salted)
    then verifies the candidate row's `api_key_hash` against the plaintext.
    """
    return hashlib.sha256(plaintext_key.encode("utf-8")).hexdigest()


def generate_api_key() -> str:
    """Mint a new API key with the configured prefix."""
    settings = get_settings()
    # 32 url-safe characters → ~192 bits of entropy.
    body = secrets.token_urlsafe(32)
    return f"{settings.api_key_prefix}{body}"


def hash_key(plaintext_key: str) -> str:
    """argon2id hash of an API key."""
    return _hasher.hash(plaintext_key)


def verify_key(plaintext_key: str, stored_hash: str) -> bool:
    """Constant-time verification of a presented key against stored hash."""
    try:
        return _hasher.verify(stored_hash, plaintext_key)
    except VerifyMismatchError:
        return False
