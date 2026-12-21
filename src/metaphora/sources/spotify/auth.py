"""Spotify sign-in with the Authorization Code flow and PKCE.

PKCE needs only the app's client ID, so no client secret is stored anywhere.
Tokens live in Metaphora's database; the refresh token is rotated when Spotify
returns a new one.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time
from dataclasses import asdict, dataclass
from urllib.parse import urlencode

import httpx

from metaphora.core.http import HttpError, request
from metaphora.core.plugins import KeyValueStore

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
SCOPES = ("playlist-read-private", "playlist-read-collaborative", "user-library-read")
_TOKENS_KEY = "spotify:tokens"
_PENDING_PREFIX = "spotify:pkce:"
_PENDING_TTL_S = 15 * 60


class NotConnected(RuntimeError):
    """No usable Spotify sign-in; someone has to connect again from the UI."""


@dataclass(slots=True)
class Tokens:
    access_token: str
    refresh_token: str
    expires_at: float
    scope: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def from_json(cls, raw: str) -> Tokens:
        return cls(**json.loads(raw))


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class SpotifyAuth:
    def __init__(
        self, http: httpx.AsyncClient, kv: KeyValueStore, client_id: str, redirect_uri: str
    ) -> None:
        self._http = http
        self._kv = kv
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self._lock = asyncio.Lock()
        self._cached: Tokens | None = None

    async def begin(self) -> str:
        """Return the URL to send the browser to."""
        verifier = _b64url(secrets.token_bytes(48))
        challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
        state = _b64url(secrets.token_bytes(16))
        pending = json.dumps({"verifier": verifier, "created": time.time()})
        await self._kv.set(_PENDING_PREFIX + state, pending)
        query = urlencode(
            {
                "client_id": self.client_id,
                "response_type": "code",
                "redirect_uri": self.redirect_uri,
                "code_challenge_method": "S256",
                "code_challenge": challenge,
                "state": state,
                "scope": " ".join(SCOPES),
            }
        )
        return f"{AUTHORIZE_URL}?{query}"

    async def complete(self, code: str, state: str) -> None:
        raw = await self._kv.get(_PENDING_PREFIX + state)
        await self._kv.set(_PENDING_PREFIX + state, None)
        if not raw:
            raise NotConnected("This sign-in link has expired or was already used. Start again.")
        pending = json.loads(raw)
        if time.time() - pending["created"] > _PENDING_TTL_S:
            raise NotConnected("This sign-in took too long. Start again.")
        await self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
                "client_id": self.client_id,
                "code_verifier": pending["verifier"],
            }
        )

    async def disconnect(self) -> None:
        self._cached = None
        await self._kv.set(_TOKENS_KEY, None)

    async def connected(self) -> bool:
        return (await self._load()) is not None

    async def access_token(self) -> str:
        async with self._lock:
            tokens = await self._load()
            if tokens is None:
                raise NotConnected("Spotify is not connected.")
            if tokens.expires_at - time.time() > 60:
                return tokens.access_token
            await self._token_request(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": tokens.refresh_token,
                    "client_id": self.client_id,
                },
                previous=tokens,
            )
            assert self._cached is not None
            return self._cached.access_token

    async def _load(self) -> Tokens | None:
        if self._cached is None:
            raw = await self._kv.get(_TOKENS_KEY)
            self._cached = Tokens.from_json(raw) if raw else None
        return self._cached

    async def _token_request(self, form: dict[str, str], previous: Tokens | None = None) -> None:
        resp = await request(self._http, "POST", TOKEN_URL, data=form)
        if resp.status_code >= 400:
            try:
                err = resp.json()
            except ValueError:
                err = {}
            if err.get("error") == "invalid_grant":
                await self.disconnect()
                raise NotConnected("Spotify sign-in was revoked or expired. Connect again.")
            raise HttpError(
                f"Spotify token request failed: {resp.status_code} {resp.text[:200]}",
                resp.status_code,
            )
        body = resp.json()
        tokens = Tokens(
            access_token=body["access_token"],
            refresh_token=body.get("refresh_token") or (previous.refresh_token if previous else ""),
            expires_at=time.time() + int(body.get("expires_in", 3600)),
            scope=body.get("scope", ""),
        )
        if not tokens.refresh_token:
            raise HttpError("Spotify did not return a refresh token.")
        self._cached = tokens
        await self._kv.set(_TOKENS_KEY, tokens.to_json())
