"""Creating and checking API keys."""

import hashlib
import secrets

KEY_PREFIX = "tmt_"


def new_api_key() -> str:
    """Return a new random key like 'tmt_Xy3...'.

    secrets.token_urlsafe uses the operating system's secure random source,
    unlike random.random(), which is predictable and must never be used for keys.
    32 bytes of randomness is far too many to guess.
    """
    return KEY_PREFIX + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    """SHA-256 of the key. Same input always gives the same hash, so we can look
    keys up by hash, but the hash can't be turned back into the key."""
    return hashlib.sha256(key.encode()).hexdigest()


def key_prefix(key: str) -> str:
    return key[:10]
