"""Users, sessions, first-run setup and TOTP/second-factor verification."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import secrets
import time
from datetime import UTC, datetime

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from metaphora.db.engine import Database
from metaphora.db.tables import KeyValue, User, utcnow
from metaphora.db.tables import Session as SessionRow
from metaphora.security import (
    SecretBox,
    hash_secret,
    new_recovery_codes,
    new_totp_secret,
    normalize_recovery_code,
    verify_secret,
    verify_totp,
)

log = logging.getLogger(__name__)

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,50}$")
MIN_PASSWORD_LENGTH = 10
SETUP_TOKEN_KEY = "auth:setup_token"
SETUP_EXPIRES_KEY = "auth:setup_token_expires"
PENDING_MINUTES = 10
SESSION_DAYS = 14


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AuthService:
    def __init__(
        self,
        db: Database,
        box: SecretBox,
        *,
        setup_ttl_minutes: int = 30,
        session_days: int = SESSION_DAYS,
    ) -> None:
        self.db = db
        self.box = box
        self.setup_ttl_minutes = setup_ttl_minutes
        self.session_days = session_days
        self.setup_token: str | None = None
        self.fail_base = 0.25
        self._failures: dict[str, int] = {}
        self._now = time.time

    # -- setup token ----------------------------------------------------------

    async def has_users(self) -> bool:
        async with self.db.session() as s:
            count = await s.scalar(select(func.count()).select_from(User))
        return bool(count)

    async def ensure_setup_token(self) -> str | None:
        """Create (rotate) a short-lived single-use token while no user exists."""
        async with self.db.session() as s:
            count = await s.scalar(select(func.count()).select_from(User))
            if count:
                return None
            token = secrets.token_urlsafe(16)
            expires = self._now() + self.setup_ttl_minutes * 60
            for key, value in (
                (SETUP_TOKEN_KEY, _token_hash(token)),
                (SETUP_EXPIRES_KEY, str(expires)),
            ):
                row = await s.get(KeyValue, key)
                if row is None:
                    s.add(KeyValue(key=key, value=value))
                else:
                    row.value, row.updated_at = value, utcnow()
        self.setup_token = token
        log.warning(
            "First-run setup token: %s (single use, valid for %d minutes; open the "
            "Metaphora URL and enter it to create the admin user)",
            token,
            self.setup_ttl_minutes,
        )
        return token

    async def _consume_setup_token_in(self, s: AsyncSession, token: str) -> bool:
        token_row = await s.get(KeyValue, SETUP_TOKEN_KEY)
        expires_row = await s.get(KeyValue, SETUP_EXPIRES_KEY)
        if token_row is None or expires_row is None:
            return False
        try:
            expires = float(expires_row.value)
        except ValueError:
            return False
        if self._now() > expires:
            return False
        if not secrets.compare_digest(token_row.value, _token_hash(token.strip())):
            return False
        await s.delete(token_row)
        await s.delete(expires_row)
        self.setup_token = None
        return True

    async def setup(self, token: str, username: str, password: str) -> tuple[User, str]:
        """Create the first user after checking the one-time setup token."""
        username = username.strip()
        if not USERNAME_RE.fullmatch(username):
            raise ValueError("Username must be 1-50 characters: letters, digits, . _ -")
        if len(password) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
        secret = new_totp_secret()
        async with self.db.session() as s:
            count = await s.scalar(select(func.count()).select_from(User))
            if count:
                raise ValueError("Setup has already been completed")
            if not await self._consume_setup_token_in(s, token):
                raise ValueError("That setup token is wrong or has expired")
            user = User(
                username=username,
                password_hash=hash_secret(password),
                totp_secret=self.box.encrypt(secret),
                recovery_codes=[],
                created_at=utcnow(),
                updated_at=utcnow(),
            )
            s.add(user)
            await s.flush()
        return user, secret

    # -- users and second factor ---------------------------------------------

    async def get_user(self, username: str) -> User | None:
        async with self.db.session() as s:
            return await s.scalar(select(User).where(User.username == username))

    async def authenticate_password(self, username: str, password: str) -> User | None:
        user = await self.get_user(username.strip())
        if user is None:
            # Spend comparable time so usernames cannot be enumerated by timing.
            verify_secret(password, hash_secret("dummy-password"))
            return None
        return user if verify_secret(password, user.password_hash) else None

    def user_totp_secret(self, user: User) -> str | None:
        return self.box.try_decrypt(user.totp_secret)

    async def confirm_second_factor(self, user: User, code: str) -> tuple[bool, list[str] | None]:
        """Verify a TOTP code or recovery code.

        On the first successful TOTP confirmation (right after setup) this
        generates the recovery codes and returns them once.
        """
        cleaned = code.strip()
        secret = self.user_totp_secret(user)
        used_totp = secret is not None and verify_totp(secret, cleaned)
        generated: list[str] | None = None
        if not used_totp:
            normalized = normalize_recovery_code(cleaned)
            hashes = list(user.recovery_codes or [])
            matched = [h for h in hashes if isinstance(h, str) and verify_secret(normalized, h)]
            if not matched:
                return False, None
            allowed = len(matched) == 1 and len({h for h in hashes if h == matched[0]}) == 1
            if not allowed:
                return False, None
            hashes.remove(matched[0])
            async with self.db.session() as s:
                row = await s.get(User, user.id)
                assert row is not None
                row.recovery_codes = hashes
                row.updated_at = utcnow()
            return True, None
        if not user.recovery_codes:
            generated = new_recovery_codes()
            hashes = [hash_secret(c) for c in generated]
            async with self.db.session() as s:
                row = await s.get(User, user.id)
                assert row is not None
                row.recovery_codes = hashes
                row.updated_at = utcnow()
        return True, generated

    async def confirm_totp_setup(self, user: User, code: str) -> list[str] | None:
        """Verify a TOTP code for a freshly reset secret and issue new recovery codes."""
        secret = self.user_totp_secret(user)
        if secret is None or not verify_totp(secret, code):
            return None
        codes = new_recovery_codes()
        hashes = [hash_secret(c) for c in codes]
        async with self.db.session() as s:
            row = await s.get(User, user.id)
            assert row is not None
            row.recovery_codes = hashes
            row.updated_at = utcnow()
        return codes

    async def change_password(self, user: User, current: str, new: str) -> bool:
        if len(new) < MIN_PASSWORD_LENGTH:
            raise ValueError(f"Password must be at least {MIN_PASSWORD_LENGTH} characters")
        if not verify_secret(current, user.password_hash):
            return False
        async with self.db.session() as s:
            row = await s.get(User, user.id)
            assert row is not None
            row.password_hash = hash_secret(new)
            row.updated_at = utcnow()
        return True

    async def reset_totp(self, user: User, password: str) -> str | None:
        if not verify_secret(password, user.password_hash):
            return None
        secret = new_totp_secret()
        async with self.db.session() as s:
            row = await s.get(User, user.id)
            assert row is not None
            row.totp_secret = self.box.encrypt(secret)
            row.recovery_codes = []
            row.updated_at = utcnow()
        return secret

    async def regenerate_recovery_codes(self, user: User, password: str) -> list[str] | None:
        if not verify_secret(password, user.password_hash):
            return None
        codes = new_recovery_codes()
        hashes = [hash_secret(c) for c in codes]
        async with self.db.session() as s:
            row = await s.get(User, user.id)
            assert row is not None
            row.recovery_codes = hashes
            row.updated_at = utcnow()
        return codes

    # -- throttling -----------------------------------------------------------

    async def failed_attempt(self, key: str) -> None:
        count = self._failures.get(key, 0) + 1
        self._failures[key] = count
        delay = min(5.0, self.fail_base * (2 ** min(count - 1, 5)))
        if delay > 0:
            await asyncio.sleep(delay)

    def clear_failures(self, key: str) -> None:
        self._failures.pop(key, None)

    # -- sessions -------------------------------------------------------------

    async def create_session(self, user_id: int, *, pending: bool) -> tuple[str, SessionRow]:
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        ttl = PENDING_MINUTES * 60 if pending else self.session_days * 86400
        now = self._now()
        row = SessionRow(
            token_hash=_token_hash(token),
            user_id=user_id,
            csrf_token=csrf,
            pending=pending,
            created_at=datetime.fromtimestamp(now, UTC),
            expires_at=datetime.fromtimestamp(now + ttl, UTC),
        )
        async with self.db.session() as s:
            s.add(row)
        return token, row

    async def rotate_session(
        self, old_token: str, user_id: int, *, pending: bool
    ) -> tuple[str, SessionRow]:
        async with self.db.session() as s:
            await s.execute(
                delete(SessionRow).where(SessionRow.token_hash == _token_hash(old_token))
            )
        return await self.create_session(user_id, pending=pending)

    async def get_session(self, token: str | None) -> SessionRow | None:
        if not token:
            return None
        async with self.db.session() as s:
            row = await s.get(SessionRow, _token_hash(token))
            if row is None:
                return None
            expires = (
                row.expires_at.replace(tzinfo=UTC)
                if row.expires_at.tzinfo is None
                else row.expires_at
            )
            if expires.timestamp() < self._now():
                await s.delete(row)
                return None
            return row

    async def delete_session(self, token: str | None) -> None:
        if not token:
            return
        async with self.db.session() as s:
            await s.execute(delete(SessionRow).where(SessionRow.token_hash == _token_hash(token)))

    async def delete_other_sessions(self, user_id: int, keep_token: str) -> None:
        async with self.db.session() as s:
            await s.execute(
                delete(SessionRow).where(
                    SessionRow.user_id == user_id,
                    SessionRow.token_hash != _token_hash(keep_token),
                )
            )
