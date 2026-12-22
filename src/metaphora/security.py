"""Password hashing, TOTP, recovery codes and the small secrets box."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
from pathlib import Path
from urllib.parse import quote

from cryptography.fernet import Fernet, InvalidToken

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
TOTP_PERIOD = 30
TOTP_DIGITS = 6
RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_secret(secret: str) -> str:
    """Hash a password or recovery code with a random salt (scrypt)."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        secret.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_secret(secret: str, encoded: str) -> bool:
    try:
        scheme, n, r, p, salt_b64, digest_b64 = encoded.split("$")
        if scheme != "scrypt":
            return False
        salt = _unb64(salt_b64)
        expected = _unb64(digest_b64)
        actual = hashlib.scrypt(
            secret.encode(), salt=salt, n=int(n), r=int(r), p=int(p), dklen=len(expected)
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _totp_key(secret: str) -> bytes:
    return base64.b32decode(secret.upper() + "=" * (-len(secret) % 8))


def totp_code(secret: str, at: float | None = None) -> str:
    step = int(time.time() if at is None else at) // TOTP_PERIOD
    digest = hmac.new(_totp_key(secret), step.to_bytes(8, "big"), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = (int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF) % (10**TOTP_DIGITS)
    return f"{value:0{TOTP_DIGITS}d}"


def verify_totp(secret: str, code: str, at: float | None = None, window: int = 1) -> bool:
    cleaned = code.strip().replace(" ", "")
    if len(cleaned) != TOTP_DIGITS or not cleaned.isdigit():
        return False
    now = time.time() if at is None else at
    return any(
        hmac.compare_digest(totp_code(secret, now + step * TOTP_PERIOD), cleaned)
        for step in range(-window, window + 1)
    )


def totp_uri(username: str, secret: str) -> str:
    label = quote(f"Metaphora:{username}", safe=":@")
    return (
        f"otpauth://totp/{label}?secret={secret}&issuer=Metaphora"
        f"&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_PERIOD}"
    )


def new_recovery_codes(count: int = 10) -> list[str]:
    def one() -> str:
        raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(8))
        return f"{raw[:4]}-{raw[4:]}"

    return [one() for _ in range(count)]


def normalize_recovery_code(code: str) -> str:
    cleaned = "".join(ch for ch in code.upper() if ch.isalnum())
    if len(cleaned) == 8:
        return f"{cleaned[:4]}-{cleaned[4:]}"
    return cleaned


class SecretBox:
    """Authenticated encryption for stored secrets, keyed by METAPHORA_SECRET_KEY."""

    def __init__(self, key_material: str) -> None:
        key = base64.urlsafe_b64encode(hashlib.sha256(key_material.encode()).digest())
        self._fernet = Fernet(key)

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, token: str) -> str:
        return self._fernet.decrypt(token.encode()).decode()

    def try_decrypt(self, token: str) -> str | None:
        try:
            return self.decrypt(token)
        except InvalidToken:
            return None


def resolve_secret_key(secret_key: str | None, data_dir: Path) -> tuple[str, str]:
    """Return (key, source). Uses METAPHORA_SECRET_KEY, or a generated file in /data."""
    if secret_key and secret_key.strip():
        return secret_key.strip(), "env"
    path = data_dir / "secret.key"
    try:
        existing = path.read_text().strip()
        if existing:
            return existing, "file"
    except FileNotFoundError:
        pass
    key = secrets.token_urlsafe(32)
    data_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(key + "\n")
    os.chmod(path, 0o600)
    return key, "file"
