"""Password hashing, TOTP, recovery codes, secret box and setup tokens."""

from __future__ import annotations

import pytest
from cryptography.fernet import InvalidToken

from metaphora.core.auth import AuthService
from metaphora.db.engine import Database
from metaphora.security import (
    SecretBox,
    hash_secret,
    new_recovery_codes,
    new_totp_secret,
    normalize_recovery_code,
    totp_code,
    verify_secret,
    verify_totp,
)


def test_password_hash_and_verify() -> None:
    encoded = hash_secret("correct-horse-battery")
    assert encoded.startswith("scrypt$")
    assert verify_secret("correct-horse-battery", encoded)
    assert not verify_secret("wrong-password", encoded)
    assert not verify_secret("x", "garbage")
    assert hash_secret("correct-horse-battery") != encoded  # random salt


def test_totp_six_digits_window_and_rejects_garbage() -> None:
    secret = new_totp_secret()
    code = totp_code(secret, at=1_700_000_000)
    assert len(code) == 6 and code.isdigit()
    assert verify_totp(secret, code, at=1_700_000_000)
    assert verify_totp(secret, code, at=1_700_000_030)
    assert verify_totp(secret, code, at=1_699_999_970)
    assert not verify_totp(secret, code, at=1_700_000_060)
    assert not verify_totp(secret, "abcdef", at=1_700_000_000)
    wrong = "000000" if code != "000000" else "111111"
    assert not verify_totp(secret, wrong, at=1_700_000_000)


def test_secret_box_encrypts_and_wrong_key_fails() -> None:
    box = SecretBox("key-one")
    token = box.encrypt("navidrome-password")
    assert token != "navidrome-password"
    assert box.decrypt(token) == "navidrome-password"
    assert SecretBox("key-one").decrypt(token) == "navidrome-password"
    other = SecretBox("key-two")
    assert other.try_decrypt(token) is None
    with pytest.raises(InvalidToken):
        other.decrypt(token)


def test_recovery_codes_format_and_hashing() -> None:
    codes = new_recovery_codes(3)
    assert len(codes) == 3 and len(set(codes)) == 3
    for code in codes:
        assert len(code) == 9 and code[4] == "-"
        normalized = normalize_recovery_code(code.lower().replace("-", " "))
        assert normalized == code
        encoded = hash_secret(code)
        assert verify_secret(normalized, encoded)


async def test_setup_token_single_use_and_expiry(db: Database) -> None:
    box = SecretBox("test-key")
    auth = AuthService(db, box, setup_ttl_minutes=30)
    auth.fail_base = 0
    token = await auth.ensure_setup_token()
    assert token and auth.setup_token == token

    with pytest.raises(ValueError):
        await auth.setup("wrong-token", "admin", "correct-horse-battery")
    user, secret = await auth.setup(token, "admin", "correct-horse-battery")
    assert user.username == "admin" and len(secret) >= 16
    assert await auth.has_users()
    with pytest.raises(ValueError):
        await auth.setup(token, "admin2", "correct-horse-battery")
    assert await auth.ensure_setup_token() is None

    # Expired tokens are refused too.
    auth2 = AuthService(db, box, setup_ttl_minutes=1)
    auth2._now = lambda: 1000.0
    expired = await auth2.ensure_setup_token()
    assert expired is None  # users already exist


async def test_setup_token_expires(db: Database) -> None:
    auth = AuthService(db, SecretBox("k"), setup_ttl_minutes=1)
    now = [1000.0]
    auth._now = lambda: now[0]
    token = await auth.ensure_setup_token()
    assert token
    now[0] += 61
    with pytest.raises(ValueError, match="expired"):
        await auth.setup(token, "admin", "correct-horse-battery")
