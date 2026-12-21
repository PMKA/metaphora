"""Navidrome clients: the Subsonic API for library and playlists, and Navidrome's
own (native) API for the one thing Subsonic can't do, uploading a playlist cover."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from typing import Any

import httpx

from metaphora.core.http import HttpError, request

SUBSONIC_VERSION = "1.16.1"
CLIENT_NAME = "metaphora"
ERR_NOT_FOUND = 70


class SubsonicError(HttpError):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"Subsonic error {code}: {message}")
        self.code = code


class SubsonicClient:
    def __init__(self, http: httpx.AsyncClient, base_url: str, user: str, password: str) -> None:
        self._http = http
        self.base_url = base_url
        self.user = user
        self._password = password

    def _auth(self) -> dict[str, str]:
        salt = secrets.token_hex(8)
        token = hashlib.md5((self._password + salt).encode(), usedforsecurity=False).hexdigest()
        return {
            "u": self.user,
            "t": token,
            "s": salt,
            "v": SUBSONIC_VERSION,
            "c": CLIENT_NAME,
            "f": "json",
        }

    async def call(
        self, method: str, params: dict[str, Any] | None = None, *, attempts: int = 5
    ) -> dict[str, Any]:
        """POST the call as a form (OpenSubsonic formPost), so long song lists fit."""
        form: dict[str, str | list[str]] = dict(self._auth())
        for key, value in (params or {}).items():
            if value is None:
                continue
            if isinstance(value, list | tuple):
                form[key] = [_fmt(v) for v in value]
            else:
                form[key] = _fmt(value)
        resp = await request(
            self._http, "POST", f"{self.base_url}/rest/{method}", data=form, attempts=attempts
        )
        if resp.status_code >= 400:
            raise HttpError(f"Navidrome {method}: HTTP {resp.status_code}", resp.status_code)
        body: dict[str, Any] = resp.json().get("subsonic-response", {})
        if body.get("status") != "ok":
            err = body.get("error") or {}
            raise SubsonicError(int(err.get("code", 0)), err.get("message", "unknown error"))
        return body


def _fmt(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


class CoverUploadError(HttpError):
    pass


class NativeClient:
    """Navidrome's own REST API, authenticated with a JWT from /auth/login."""

    HEADER = "X-ND-Authorization"

    def __init__(self, http: httpx.AsyncClient, base_url: str, user: str, password: str) -> None:
        self._http = http
        self.base_url = base_url
        self.user = user
        self._password = password
        self._token: str | None = None
        self._lock = asyncio.Lock()

    async def _login(self) -> str:
        resp = await request(
            self._http,
            "POST",
            f"{self.base_url}/auth/login",
            json={"username": self.user, "password": self._password},
        )
        if resp.status_code != 200:
            raise HttpError(f"Navidrome login failed: HTTP {resp.status_code}", resp.status_code)
        token: str = resp.json()["token"]
        return token

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        for attempt in (1, 2):
            async with self._lock:
                if self._token is None:
                    self._token = await self._login()
                token = self._token
            resp = await request(
                self._http,
                method,
                f"{self.base_url}/api{path}",
                headers={self.HEADER: f"Bearer {token}"},
                **kwargs,
            )
            if resp.status_code == 401 and attempt == 1:
                self._token = None
                continue
            if refreshed := resp.headers.get(self.HEADER):
                self._token = refreshed
            return resp
        raise AssertionError("unreachable")

    async def upload_playlist_image(
        self, playlist_id: str, image: bytes, content_type: str
    ) -> None:
        ext = {"image/png": "png", "image/webp": "webp", "image/gif": "gif"}.get(
            content_type, "jpg"
        )
        resp = await self._send(
            "POST",
            f"/playlist/{playlist_id}/image",
            files={"image": (f"cover.{ext}", image, content_type)},
        )
        if resp.status_code == 403:
            raise CoverUploadError(
                "Navidrome refused the cover upload. Turn on EnableArtworkUpload in Navidrome, "
                "or use an admin account, and make sure this user owns the playlist.",
                403,
            )
        if resp.status_code >= 400:
            raise CoverUploadError(
                f"Cover upload failed: HTTP {resp.status_code} {resp.text[:200]}", resp.status_code
            )
