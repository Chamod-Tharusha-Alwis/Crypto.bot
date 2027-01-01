"""Fernet symmetric encryption at rest using CREDENTIALS_MASTER_KEY (stored outside the DB)."""

from __future__ import annotations

import base64
import hashlib
import secrets

from cryptography.fernet import Fernet, InvalidToken

from app.config import get_settings


def _build_fernet() -> Fernet:
    settings = get_settings()
    raw_master = (settings.credentials_master_key or "").strip()
    if raw_master:
        try:
            # Accept either a ready-to-use Fernet key or an arbitrary high-entropy passphrase.
            return Fernet(raw_master.encode("utf-8"))
        except Exception:
            derived = base64.urlsafe_b64encode(hashlib.sha256(raw_master.encode("utf-8")).digest())
            return Fernet(derived)
    # Dev/test fallback derived from JWT_SECRET_KEY (outside DB). Production MUST set CREDENTIALS_MASTER_KEY.
    fallback = base64.urlsafe_b64encode(
        hashlib.sha256(f"aegisquant-master:{settings.jwt_secret_key}".encode("utf-8")).digest()
    )
    return Fernet(fallback)


def encrypt_secret(plaintext: str) -> str:
    """Encrypt a secret string for at-rest storage. Never returns plaintext."""
    if not plaintext:
        raise ValueError("Cannot encrypt empty secret.")
    return _build_fernet().encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_secret(ciphertext: str) -> str:
    """Decrypt an at-rest Fernet ciphertext. Raises ValueError if tampered or wrong master key."""
    try:
        return _build_fernet().decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Failed to decrypt stored credential (invalid token or master key mismatch).") from exc


def hash_one_time_token(raw_token: str) -> str:
    """SHA-256 hex digest for email verification & password reset tokens (never store raw tokens)."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_one_time_token() -> tuple[str, str]:
    """Return (raw_token_for_email, sha256_hash_for_db)."""
    raw = secrets.token_urlsafe(32)
    return raw, hash_one_time_token(raw)
