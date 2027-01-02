"""Fernet symmetric encryption at rest using CREDENTIALS_MASTER_KEY (stored outside the DB).

Supports safe non-breaking inspection and atomic key rotation from the JWT_SECRET_KEY
fallback (or an older master key) to a dedicated CREDENTIALS_MASTER_KEY without ever
making existing encrypted keys or 2FA secrets unreadable.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings


def _fernet_from_raw(raw_key: str) -> Fernet:
    key_str = (raw_key or "").strip()
    if not key_str:
        raise ValueError("Encryption key cannot be empty.")
    try:
        return Fernet(key_str.encode("utf-8"))
    except Exception:
        derived = base64.urlsafe_b64encode(hashlib.sha256(key_str.encode("utf-8")).digest())
        return Fernet(derived)


def _fallback_fernet(jwt_secret: str | None = None) -> Fernet:
    secret = jwt_secret if jwt_secret is not None else get_settings().jwt_secret_key
    fallback = base64.urlsafe_b64encode(
        hashlib.sha256(f"aegisquant-master:{secret}".encode("utf-8")).digest()
    )
    return Fernet(fallback)


def is_using_fallback_master_key() -> bool:
    """Return True when CREDENTIALS_MASTER_KEY is unset and JWT_SECRET_KEY fallback is active."""
    return not bool((get_settings().credentials_master_key or "").strip())


def _build_fernet() -> Fernet:
    settings = get_settings()
    raw_master = (settings.credentials_master_key or "").strip()
    if raw_master:
        return _fernet_from_raw(raw_master)
    # Dev/test fallback derived from JWT_SECRET_KEY (outside DB). Production SHOULD migrate to CREDENTIALS_MASTER_KEY.
    return _fallback_fernet(settings.jwt_secret_key)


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


def inspect_encryption_state(session: Session) -> dict[str, Any]:
    """Safely inspect all encrypted DB rows (UserExchangeKey + User.totp_secret_encrypted)
    without printing or returning any plaintext secret.

    Reports whether each ciphertext decrypts with CREDENTIALS_MASTER_KEY, JWT_SECRET_KEY fallback,
    or neither (unreadable).
    """
    from app.db.models import User, UserExchangeKey

    settings = get_settings()
    dedicated_f = (
        _fernet_from_raw(settings.credentials_master_key)
        if (settings.credentials_master_key or "").strip()
        else None
    )
    fallback_f = _fallback_fernet(settings.jwt_secret_key)

    def _classify(ct: str | None) -> str | None:
        if not ct:
            return None
        b = ct.encode("utf-8")
        if dedicated_f is not None:
            try:
                dedicated_f.decrypt(b)
                return "dedicated_master_key"
            except InvalidToken:
                pass
        try:
            fallback_f.decrypt(b)
            return "jwt_fallback_key"
        except InvalidToken:
            return "unreadable"

    key_rows = list(session.scalars(select(UserExchangeKey)).all())
    totp_users = list(
        session.scalars(select(User).where(User.totp_secret_encrypted.is_not(None))).all()
    )

    counts = {"dedicated_master_key": 0, "jwt_fallback_key": 0, "unreadable": 0}
    for kr in key_rows:
        for ct in (kr.api_key_encrypted, kr.api_secret_encrypted):
            cls = _classify(ct)
            if cls:
                counts[cls] += 1
    for u in totp_users:
        cls = _classify(u.totp_secret_encrypted)
        if cls:
            counts[cls] += 1

    total_ciphertexts = sum(counts.values())
    return {
        "using_fallback_master_key": is_using_fallback_master_key(),
        "exchange_key_rows": len(key_rows),
        "totp_secret_rows": len(totp_users),
        "total_ciphertexts": total_ciphertexts,
        "decrypted_by_dedicated_key": counts["dedicated_master_key"],
        "decrypted_by_jwt_fallback": counts["jwt_fallback_key"],
        "unreadable_ciphertexts": counts["unreadable"],
        "safe_to_set_new_key_directly": total_ciphertexts == 0,
    }


def rotate_credentials_master_key(
    session: Session,
    new_master_key: str,
    old_master_key: str | None = None,
) -> dict[str, Any]:
    """Atomically re-encrypt all stored API keys & 2FA secrets to `new_master_key`.

    Tries `old_master_key` (if provided), current `CREDENTIALS_MASTER_KEY` (if set), and
    the `JWT_SECRET_KEY` fallback to decrypt each row. If ANY row cannot be decrypted,
    raises ValueError and rolls back the transaction so zero rows are ever corrupted.
    """
    from app.db.models import User, UserExchangeKey

    new_f = _fernet_from_raw(new_master_key)
    settings = get_settings()
    readers: list[Fernet] = []
    if old_master_key and old_master_key.strip():
        readers.append(_fernet_from_raw(old_master_key))
    if (settings.credentials_master_key or "").strip():
        readers.append(_fernet_from_raw(settings.credentials_master_key))
    readers.append(_fallback_fernet(settings.jwt_secret_key))
    readers.append(new_f)  # idempotent if already rotated

    def _reencrypt(ct: str, label: str) -> str:
        raw_bytes = ct.encode("utf-8")
        for f in readers:
            try:
                plain = f.decrypt(raw_bytes)
                return new_f.encrypt(plain).decode("utf-8")
            except InvalidToken:
                continue
        raise ValueError(f"Cannot decrypt {label} with any available key; aborting rotation safely.")

    key_rows = list(session.scalars(select(UserExchangeKey)).all())
    totp_users = list(
        session.scalars(select(User).where(User.totp_secret_encrypted.is_not(None))).all()
    )

    try:
        for kr in key_rows:
            kr.api_key_encrypted = _reencrypt(kr.api_key_encrypted, f"UserExchangeKey#{kr.id}.api_key")
            kr.api_secret_encrypted = _reencrypt(kr.api_secret_encrypted, f"UserExchangeKey#{kr.id}.api_secret")
        for u in totp_users:
            if u.totp_secret_encrypted:
                u.totp_secret_encrypted = _reencrypt(u.totp_secret_encrypted, f"User#{u.id}.totp_secret")
        session.commit()
    except Exception:
        session.rollback()
        raise

    return {
        "rotated_exchange_key_rows": len(key_rows),
        "rotated_totp_rows": len(totp_users),
        "status": "rotated",
    }


def hash_one_time_token(raw_token: str) -> str:
    """SHA-256 hex digest for email verification & password reset tokens (never store raw tokens)."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_one_time_token() -> tuple[str, str]:
    """Return (raw_token_for_email, sha256_hash_for_db)."""
    raw = secrets.token_urlsafe(32)
    return raw, hash_one_time_token(raw)
