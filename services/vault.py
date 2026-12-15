"""Encrypted-at-rest helpers for social account credentials.

The Fernet master key comes from SOCIAL_VAULT_KEY. For local single-operator
installs without that env var, a key is generated once into data/vault.key.
Plaintext tokens are never logged or persisted outside publisher.db ciphertext.
"""
from __future__ import annotations

import logging
import os
import stat
from pathlib import Path
from typing import Dict, Optional

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_KEY_PATH = _PROJECT_ROOT / "data" / "vault.key"
_fernets: Dict[str, Fernet] = {}
_warned_generated_key = False


class VaultError(RuntimeError):
    """Vault key or ciphertext failure; never carries plaintext secrets."""


def _validate_key(key: str) -> bytes:
    raw = key.strip().encode("utf-8")
    try:
        Fernet(raw)
    except Exception as e:
        raise VaultError("SOCIAL_VAULT_KEY must be a urlsafe-base64 32-byte Fernet key") from e
    return raw


def _key_path() -> Path:
    return Path(os.getenv("SOCIAL_VAULT_KEY_PATH", str(_DEFAULT_KEY_PATH)))


def get_master_key() -> bytes:
    """Resolves the vault master key without ever printing it."""
    env_key = os.getenv("SOCIAL_VAULT_KEY", "").strip()
    if env_key:
        return _validate_key(env_key)

    path = _key_path()
    if path.exists():
        raw = path.read_bytes().strip()
        _validate_key(raw.decode("utf-8"))
        try:
            path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
        return raw

    global _warned_generated_key
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = Fernet.generate_key()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
    except FileExistsError:
        raw = path.read_bytes().strip()
        _validate_key(raw.decode("utf-8"))
        return raw
    except OSError as e:
        raise VaultError(f"Cannot create social vault key at {path}") from e
    try:
        path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
    if not _warned_generated_key:
        logger.warning(
            "SOCIAL_VAULT_KEY absent — generated local vault key at %s. "
            "Back it up with publisher.db; losing it makes stored social tokens unreadable.",
            path,
        )
        _warned_generated_key = True
    return raw


def generate_key() -> str:
    """Generates a fresh operator key for .env/deploy templates."""
    return Fernet.generate_key().decode("ascii")


def _fernet(key: Optional[str | bytes] = None) -> Fernet:
    raw = key.encode("utf-8") if isinstance(key, str) else key
    if raw is None:
        raw = get_master_key()
    cache_key = raw.decode("ascii", errors="ignore")
    if cache_key not in _fernets:
        try:
            _fernets[cache_key] = Fernet(raw)
        except Exception as e:
            raise VaultError("Invalid social vault key") from e
    return _fernets[cache_key]


def encrypt_token(plaintext: str, key: Optional[str | bytes] = None) -> str:
    if not isinstance(plaintext, str) or not plaintext:
        raise ValueError("encrypt_token requires non-empty plaintext")
    return _fernet(key).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_token(ciphertext: str, key: Optional[str | bytes] = None) -> str:
    if not ciphertext:
        raise ValueError("decrypt_token requires ciphertext")
    try:
        return _fernet(key).decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except InvalidToken as e:
        raise VaultError("Cannot decrypt social account token — vault key mismatch or corrupted ciphertext") from e
