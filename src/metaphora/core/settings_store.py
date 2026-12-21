"""Database-backed configuration overrides for source/target credentials."""

from __future__ import annotations

import logging
from typing import Any

from pydantic import SecretStr
from sqlalchemy import delete, select

from metaphora.db.engine import Database
from metaphora.db.tables import Setting, utcnow
from metaphora.security import SecretBox

log = logging.getLogger(__name__)

MANAGED_KEYS = ("spotify_client_id", "navidrome_url", "navidrome_user", "navidrome_password")
SECRET_KEYS = frozenset({"navidrome_password"})


def env_defaults(settings: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for key in MANAGED_KEYS:
        value = getattr(settings, key)
        if isinstance(value, SecretStr):
            out[key] = value.get_secret_value()
        elif isinstance(value, str):
            out[key] = value
        else:
            out[key] = ""
    return out


class SettingsStore:
    """DB values override env defaults; blank values are treated as unset."""

    def __init__(self, db: Database, box: SecretBox, defaults: dict[str, str]) -> None:
        self.db = db
        self.box = box
        self.defaults = defaults

    async def _load_raw(self) -> dict[str, str]:
        async with self.db.session() as s:
            rows = (await s.scalars(select(Setting))).all()
        out: dict[str, str] = {}
        for row in rows:
            value = row.value
            if row.key in SECRET_KEYS:
                decrypted = self.box.try_decrypt(value)
                if decrypted is None:
                    log.warning(
                        "Could not decrypt stored setting %r (secret key changed?); "
                        "re-enter it in Setup",
                        row.key,
                    )
                    continue
                value = decrypted
            if value.strip():
                out[row.key] = value
        return out

    async def apply(self, settings: Any) -> dict[str, str]:
        overrides = await self._load_raw()
        for key in MANAGED_KEYS:
            value = overrides.get(key) or self.defaults.get(key, "")
            if key == "navidrome_url":
                value = value.rstrip("/")
            if key in SECRET_KEYS:
                setattr(settings, key, SecretStr(value) if value else None)
            else:
                setattr(settings, key, value or None)
        return overrides

    async def set(self, key: str, value: str) -> None:
        if key not in MANAGED_KEYS:
            raise ValueError(f"Unknown setting {key}")
        async with self.db.session() as s:
            row = await s.get(Setting, key)
            if value == "":
                if row is not None:
                    await s.delete(row)
                return
            stored = self.box.encrypt(value) if key in SECRET_KEYS else value
            if row is None:
                s.add(Setting(key=key, value=stored, updated_at=utcnow()))
            else:
                row.value, row.updated_at = stored, utcnow()

    async def clear_all(self) -> None:
        async with self.db.session() as s:
            await s.execute(delete(Setting))
