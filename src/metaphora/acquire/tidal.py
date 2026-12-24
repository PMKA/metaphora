"""Tidal catalog search, resolution and downloads through the tiddl CLI.

The Tidal session is tiddl's ``auth.json`` under ``TIDDL_PATH`` (written by the
one-time ``tiddl auth login``). Tokens are only ever sent as HTTP headers or
passed to tiddl through the environment; nothing here logs a token.

Resolution reuses :mod:`metaphora.core.matching` so Tidal candidates follow the
same rules as the library matcher (ISRC, exact, fuzzy, version-word guard and
the ambiguity margin). An ISRC hit must also agree with the source on title,
artist and version, or it is refused as an ISRC conflict (`isrc_conflict`), and
on duration (`isrc_length_conflict`); either way resolution falls back to the
title+artist search, and the search path never re-accepts that same-ISRC
candidate. Downloads try Tidal first and only accept real FLAC files whose tags
match the Spotify track they were resolved for.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx
import mutagen
from mutagen.flac import FLAC, Picture
from rapidfuzz import fuzz

from metaphora.acquire.sources import QualityOption, declared_qualities
from metaphora.acquire.tags import read_tags, write_full_tags
from metaphora.config import Settings
from metaphora.core.matching import (
    LibraryIndex,
    Matcher,
    MatcherConfig,
    artist_keys,
    clean_title,
    version_words,
)
from metaphora.core.models import LibraryTrack, MatchMethod, SourceTrack
from metaphora.db.tables import Track

log = logging.getLogger(__name__)

TIDAL_QUALITIES = ("high", "max")
TIDAL_QUALITY_LABELS = {"high": "high (FLAC 16/44.1)", "max": "max (up to 24/192)"}
API_V1 = "https://api.tidal.com/v1"
API_V2 = "https://openapi.tidal.com/v2"
COVER_URL = "https://resources.tidal.com/images/{cover}/{size}x{size}.jpg"
VERIFY_DURATION_TOLERANCE_S = 5.0
# Tidal album items are paginated; 100 is the endpoint's page size.
_ALBUM_ITEMS_LIMIT = 100
_ALBUM_ITEMS_MAX_PAGES = 100
# Bump when resolution rules change so cached resolve rows are re-checked.
RESOLVER_VERSION = 1

# Tidal bitrates used only for a progress-bar estimate; the real size is read from disk.
_ESTIMATE_BITRATE = {"high": 1_411_200, "max": 4_608_000}

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Lines rich draws around and inside a traceback.
_BOX_CHARS = ("╭", "│", "╰", "─")
# The only places tiddl reports what Tidal answered:
#   "API Error: <message>, <status>/<sub status> (track/<id>)" and "ApiError: ..."
#   "Error <title> - <message>" when the stream request is refused (no status, exit 0)
_API_ERROR_RE = re.compile(
    r"^(?:API Error|(?:\w+\.)*ApiError): (?P<message>.*), (?P<status>\d{3})/[^\s/]*(?: \(.*\))?$"
)
_STREAM_ERROR_RE = re.compile(r"^Error .* - (?P<message>.+)$")
_THROTTLE_MESSAGE_RE = re.compile(r"too\s*many\s*requests|rate[\s_-]*limit|abuse", re.IGNORECASE)
# A 403 without a JSON body is an edge block page, not an answer about the track.
_BLOCK_PAGE_RE = re.compile(r"does not contain valid json", re.IGNORECASE)
#   "Error: <status> Client Error: ... for url: ..." when the token refresh is refused
_AUTH_HTTP_RE = re.compile(
    r"^(?:Error|(?:\w+\.)*HTTPError): (?P<status>\d{3}) Client Error: .*"
    r"for url: https://auth\.tidal\.com/"
)
# tiddl's own complaints about its login, and Tidal's wording inside a reported message.
_LOGIN_RE = re.compile(
    r"^(?:(?:Error|AssertionError): )?(?:(?:Auth|Refresh) Token is missing|Not logged in|"
    r"401 Unauthori[sz]ed)",
    re.IGNORECASE,
)
_AUTH_MESSAGE_RE = re.compile(
    r"unauthori[sz]ed|invalid[_\s]?grant|token\s*(?:has\s*)?expired|expired\s*token|"
    r"refresh[\s_-]*token|authentication",
    re.IGNORECASE,
)
_UNAVAILABLE_RE = re.compile(
    r"can'?t\s*stream|not\s+available|unavailable|does\s+not\s+exist|track\s+not\s+found",
    re.IGNORECASE,
)
_NOT_STREAMABLE_RE = re.compile(
    r"can(?:'t|not)\s*stream|not\s+streamable|won'?t\s+stream|cannot\s+be\s+streamed|"
    r"licen[cs]ed\s+elsewhere",
    re.IGNORECASE,
)


def _tiddl_messages(text: str) -> Iterator[tuple[str, int | None]]:
    """Each message in tiddl's output with the HTTP status it reports, if any.

    Traceback frames quote source code and line numbers, and progress lines quote
    track titles. Neither says anything about what Tidal answered, so both are left out.
    """
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith((*_BOX_CHARS, "Downloaded ", "Skipping ")):
            continue
        if line.startswith("Can't stream "):
            yield "Can't stream", None
        elif match := _API_ERROR_RE.match(line):
            yield match["message"], int(match["status"])
        elif match := _STREAM_ERROR_RE.match(line):
            yield match["message"], None
        else:
            yield line, None


def is_tidal_not_streamable(text: str) -> bool:
    return any(_NOT_STREAMABLE_RE.search(message) for message, _ in _tiddl_messages(text))


def is_tidal_rate_limit(text: str) -> bool:
    """True only when tiddl reports that Tidal itself throttled a request."""
    for raw in text.splitlines():
        line = raw.strip()
        if match := _AUTH_HTTP_RE.match(line):
            if match["status"] == "429":
                return True
        elif match := _API_ERROR_RE.match(line):
            message, status = match["message"], match["status"]
            if status == "429":
                return True
            if status == "403" and (
                _THROTTLE_MESSAGE_RE.search(message) or _BLOCK_PAGE_RE.search(message)
            ):
                return True
        elif (match := _STREAM_ERROR_RE.match(line)) and _THROTTLE_MESSAGE_RE.search(
            match["message"]
        ):
            return True
    return False


def is_tidal_auth_error(text: str) -> bool:
    """True only when tiddl reports that the Tidal login itself is not accepted.

    This pauses the whole source too, so it is as strict as ``is_tidal_rate_limit``.
    """
    for raw in text.splitlines():
        line = raw.strip()
        if _LOGIN_RE.match(line):
            return True
        if match := _AUTH_HTTP_RE.match(line):
            if match["status"] in ("400", "401"):
                return True
        elif match := _API_ERROR_RE.match(line):
            if match["status"] == "401" or _AUTH_MESSAGE_RE.search(match["message"]):
                return True
        elif (match := _STREAM_ERROR_RE.match(line)) and _AUTH_MESSAGE_RE.search(match["message"]):
            return True
    return False


def is_tidal_unavailable(text: str) -> bool:
    return any(
        status == 404 or _UNAVAILABLE_RE.search(message)
        for message, status in _tiddl_messages(text)
    )


class TidalError(RuntimeError):
    """A Tidal API or CLI problem; the message never contains a token."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class TidalRateLimited(TidalError):
    pass


class TidalUnauthorized(TidalError):
    pass


class TidalUnavailable(TidalError):
    pass


# -- auth ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TidalSession:
    token: str
    user_id: str
    country_code: str
    expires_at: int
    has_refresh: bool

    def expired(self, now: float | None = None) -> bool:
        return self.expires_at <= int(time.time() if now is None else now)


@dataclass(frozen=True, slots=True)
class TidalAuthState:
    status: Literal["signed_in", "not_signed_in", "expired"]
    session: TidalSession | None = None
    detail: str = ""


def _proxy_env(proxy: str | None) -> dict[str, str]:
    if not proxy:
        return {}
    return {
        "HTTPS_PROXY": proxy,
        "https_proxy": proxy,
        "ALL_PROXY": proxy,
        "all_proxy": proxy,
        "HTTP_PROXY": proxy,
        "http_proxy": proxy,
    }


class TidalAuth:
    """Reads tiddl's auth.json, reloading it when the file changes."""

    def __init__(self, tiddl_dir: Path, *, now: Callable[[], float] | None = None) -> None:
        self.dir = Path(tiddl_dir)
        self._now = now
        self._stamp: tuple[int, int] | None = None
        self._cached: TidalSession | None = None
        self._load_error = ""

    @property
    def path(self) -> Path:
        return self.dir / "auth.json"

    def _read_file(self) -> TidalSession | None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._load_error = "No Tidal session yet (run tiddl auth login)"
            return None
        except (OSError, ValueError):
            self._load_error = "Tidal session file is unreadable (run tiddl auth login)"
            return None
        if not isinstance(raw, dict):
            self._load_error = "Tidal session file is unreadable (run tiddl auth login)"
            return None
        token = str(raw.get("token") or "").strip()
        user_id = str(raw.get("user_id") or "").strip()
        if not token or not user_id:
            self._load_error = "Not signed in to Tidal (run tiddl auth login)"
            return None
        try:
            expires_at = int(raw.get("expires_at") or 0)
        except (TypeError, ValueError):
            expires_at = 0
        refresh = str(raw.get("refresh_token") or "").strip()
        self._load_error = ""
        return TidalSession(
            token=token,
            user_id=user_id,
            country_code=str(raw.get("country_code") or "").strip(),
            expires_at=expires_at,
            has_refresh=bool(refresh),
        )

    def _reload_if_changed(self) -> None:
        try:
            st = self.path.stat()
            stamp = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._stamp, self._cached, self._load_error = None, None, ""
            self._load_error = "No Tidal session yet (run tiddl auth login)"
            return
        if self._stamp == stamp and self._cached is not None:
            return
        self._stamp = stamp
        self._cached = self._read_file()

    def session(self) -> TidalSession | None:
        self._reload_if_changed()
        return self._cached

    def last_refreshed_at(self) -> datetime | None:
        """mtime of auth.json: when the session was last written/refreshed."""
        try:
            return datetime.fromtimestamp(self.path.stat().st_mtime, tz=UTC)
        except OSError:
            return None

    def state(self) -> TidalAuthState:
        session = self.session()
        if session is None:
            return TidalAuthState(
                "not_signed_in", None, self._load_error or "Not signed in to Tidal"
            )
        if session.expired(self._now() if self._now else None):
            return TidalAuthState(
                "expired",
                session,
                "Tidal session expired — run tiddl auth login in the container",
            )
        return TidalAuthState("signed_in", session, f"Signed in as user {session.user_id}")

    def country(self, fallback: str = "NZ") -> str:
        session = self.session()
        if session and session.country_code:
            return session.country_code.upper()
        return fallback.upper()


# -- API client ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TidalTrack:
    id: str
    title: str
    artists: tuple[str, ...]
    album: str = ""
    album_artist: str = ""
    duration_s: int | None = None
    isrc: str | None = None
    track_number: int | None = None
    disc_number: int | None = None
    album_date: str | None = None
    album_total: int | None = None
    cover_id: str | None = None
    audio_modes: tuple[str, ...] = ()
    audio_quality: str = ""
    stream_ready: bool | None = None
    allow_streaming: bool | None = None
    album_id: str = ""
    hires: bool = False

    @property
    def flac(self) -> bool:
        """False when Tidal only offers this track in a lossy or Atmos-only format."""
        return not self.atmos_only and self.audio_quality.upper() not in ("LOW", "HIGH")

    @property
    def streamable(self) -> bool:
        """False only when Tidal explicitly flags this copy as not streamable."""
        return self.stream_ready is not False and self.allow_streaming is not False

    @property
    def artist(self) -> str:
        return self.artists[0] if self.artists else ""

    @property
    def atmos_only(self) -> bool:
        """True when Tidal offers this track in Dolby Atmos only (nothing stereo to fetch)."""
        modes = {mode.strip().upper() for mode in self.audio_modes if mode.strip()}
        return bool(modes) and all("ATMOS" in mode for mode in modes)

    @property
    def label(self) -> str:
        if self.album:
            return f"{self.artist} - {self.title} ({self.album})"
        return f"{self.artist} - {self.title}"

    def as_library_track(self) -> LibraryTrack:
        return LibraryTrack(
            target_id=self.id,
            title=self.title,
            artist=self.artist,
            artists=self.artists,
            album=self.album,
            album_artist=self.album_artist,
            duration_s=self.duration_s,
            isrcs=(self.isrc,) if self.isrc else (),
        )


def _clean_cover_id(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _audio_modes(value: Any) -> tuple[str, ...]:
    """Read the v1 ``audioModes`` list (missing or unexpected shapes mean unknown)."""
    if not isinstance(value, list):
        return ()
    return tuple(str(mode).strip() for mode in value if isinstance(mode, str) and mode.strip())


def _audio_quality(data: dict[str, Any]) -> str:
    quality = str(data.get("audioQuality") or "").strip()
    meta = data.get("mediaMetadata")
    if isinstance(meta, dict):
        tags = meta.get("tags")
        if isinstance(tags, list) and any(str(tag).upper() == "HIRES_LOSSLESS" for tag in tags):
            quality = quality or "HIRES_LOSSLESS"
        elif not quality:
            quality = str(meta.get("audioQuality") or "").strip()
    return quality


def _is_hires(data: dict[str, Any]) -> bool:
    meta = data.get("mediaMetadata")
    tags = meta.get("tags") if isinstance(meta, dict) else None
    return "HIRES_LOSSLESS" in tags if isinstance(tags, list) else False


def _track_from_v1(data: dict[str, Any]) -> TidalTrack:
    """Map a Tidal v1 track object (search item or track detail) to TidalTrack."""
    title = str(data.get("title") or "")
    version = str(data.get("version") or "").strip()
    if version and version.casefold() not in title.casefold():
        title = f"{title} ({version})"
    names: list[str] = []
    primary = data.get("artist")
    if isinstance(primary, dict) and str(primary.get("name") or "").strip():
        names.append(str(primary["name"]).strip())
    for entry in data.get("artists") or []:
        if isinstance(entry, dict):
            name = str(entry.get("name") or "").strip()
            if name and name not in names:
                names.append(name)
    album_raw = data.get("album")
    album_data: dict[str, Any] = album_raw if isinstance(album_raw, dict) else {}
    album = str(album_data.get("title") or "")
    album_artist = ""
    album_artist_data = album_data.get("artist")
    if isinstance(album_artist_data, dict):
        album_artist = str(album_artist_data.get("name") or "").strip()
    if not album_artist and names:
        album_artist = names[0]
    isrc = str(data.get("isrc") or "").strip() or None
    duration = data.get("duration")
    try:
        duration_s = int(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration_s = None
    return TidalTrack(
        id=str(data.get("id") or ""),
        title=title,
        artists=tuple(names),
        album=album,
        album_artist=album_artist,
        duration_s=duration_s,
        isrc=isrc,
        track_number=data.get("trackNumber") if isinstance(data.get("trackNumber"), int) else None,
        disc_number=data.get("volumeNumber") if isinstance(data.get("volumeNumber"), int) else None,
        cover_id=_clean_cover_id(album_data.get("cover")),
        audio_modes=_audio_modes(data.get("audioModes")),
        audio_quality=_audio_quality(data),
        stream_ready=data.get("streamReady") if isinstance(data.get("streamReady"), bool) else None,
        allow_streaming=(
            data.get("allowStreaming") if isinstance(data.get("allowStreaming"), bool) else None
        ),
        album_id=str(album_data.get("id") or "") if album_data.get("id") is not None else "",
        hires=_is_hires(data),
    )


@dataclass(frozen=True, slots=True)
class TidalAlbum:
    """A Tidal release (album, EP or single) with its ordered tracks."""

    id: str
    title: str
    artist: str
    album_artist: str = ""
    year: str | None = None
    track_total: int = 0
    cover_id: str | None = None
    tracks: tuple[TidalTrack, ...] = ()
    disc_total: int = 0


@dataclass(frozen=True, slots=True)
class TidalCatalog:
    """One page of catalog search results; the totals cover every page."""

    tracks: tuple[TidalTrack, ...] = ()
    albums: tuple[TidalAlbum, ...] = ()
    tracks_total: int = 0
    albums_total: int = 0


_TIDAL_LINK_RE = re.compile(
    r"^(?:https?://)?(?:www\.|listen\.)?tidal\.com/(?P<path>[^?#\s]+)", re.IGNORECASE
)


def cover_url(cover_id: str | None, size: int) -> str | None:
    return COVER_URL.format(cover=cover_id.replace("-", "/"), size=size) if cover_id else None


def is_tidal_link(text: str) -> bool:
    return _TIDAL_LINK_RE.match(text.strip()) is not None


def parse_tidal_link(text: str) -> tuple[Literal["track", "album"], str] | None:
    """The track or album a pasted Tidal link points at (None for anything else)."""
    link = _TIDAL_LINK_RE.match(text.strip())
    if link is None:
        return None
    path = link["path"]
    # /album/1/track/2 is a link to the track, so look for a track first.
    if found := re.search(r"(?:^|/)track/(\d+)(?:/|$)", path):
        return "track", found[1]
    if found := re.search(r"(?:^|/)album/(\d+)(?:/|$)", path):
        return "album", found[1]
    return None


def _search_block(data: dict[str, Any], name: str) -> tuple[list[dict[str, Any]], int]:
    block = data.get(name)
    if not isinstance(block, dict) or not isinstance(block.get("items"), list):
        return [], 0
    items = [item for item in block["items"] if isinstance(item, dict) and item.get("id")]
    total = block.get("totalNumberOfItems")
    return items, total if isinstance(total, int) else len(items)


def _album_item_track(raw: Any) -> dict[str, Any] | None:
    """Unwrap one ``/albums/{id}/items`` entry: ``{item: <track>, type: "track"}``."""
    if not isinstance(raw, dict):
        return None
    entry_type = raw.get("type")
    if isinstance(entry_type, str) and entry_type and entry_type != "track":
        return None
    inner = raw.get("item")
    if isinstance(inner, dict):
        return inner if inner.get("id") else None
    return raw if raw.get("id") else None


def _album_from_v1(
    data: dict[str, Any],
    items: list[Any] | None = None,
) -> TidalAlbum:
    artist = ""
    artist_data = data.get("artist")
    if isinstance(artist_data, dict):
        artist = str(artist_data.get("name") or "").strip()
    artists_data = data.get("artists")
    if not artist and isinstance(artists_data, list):
        for entry in artists_data:
            if isinstance(entry, dict) and str(entry.get("name") or "").strip():
                artist = str(entry["name"]).strip()
                break
    release_date = str(data.get("releaseDate") or "").strip()
    year = release_date[:4] if len(release_date) >= 4 else (release_date or None)
    cover_id = _clean_cover_id(data.get("cover"))
    album_ref: dict[str, Any] = {
        "id": data.get("id"),
        "title": str(data.get("title") or ""),
        "cover": data.get("cover"),
        "artist": data.get("artist") or {},
    }
    item_list = items if isinstance(items, list) else []
    tracks: list[TidalTrack] = []
    for raw in item_list:
        state = _album_item_track(raw)
        if state is None:
            continue
        entry = dict(state)
        if not isinstance(entry.get("album"), dict):
            entry["album"] = album_ref
        parsed = _track_from_v1(entry)
        tracks.append(
            TidalTrack(
                id=parsed.id,
                title=parsed.title,
                artists=parsed.artists or ((artist,) if artist else ()),
                album=parsed.album or str(data.get("title") or ""),
                album_artist=artist or parsed.album_artist,
                duration_s=parsed.duration_s,
                isrc=parsed.isrc,
                track_number=parsed.track_number,
                disc_number=parsed.disc_number,
                album_date=parsed.album_date or release_date or None,
                album_total=None,
                cover_id=parsed.cover_id or cover_id,
                audio_modes=parsed.audio_modes,
                audio_quality=parsed.audio_quality,
                stream_ready=parsed.stream_ready,
                allow_streaming=parsed.allow_streaming,
                album_id=str(data.get("id") or ""),
                hires=parsed.hires,
            )
        )
    # numberOfTracks / numberOfVolumes describe the main edition and can under-count
    # the real item list (e.g. a compilation of several discs): prefer what /items returned
    # and fall back to the metadata only when no items were loaded.
    meta_total = data.get("numberOfTracks")
    meta_discs = data.get("numberOfVolumes")
    meta_total = meta_total if isinstance(meta_total, int) and meta_total > 0 else 0
    meta_discs = meta_discs if isinstance(meta_discs, int) and meta_discs > 0 else 0
    total = len(tracks) or meta_total
    if total:
        tracks = [replace(t, album_total=total) for t in tracks]
    disc_numbers = {
        t.disc_number for t in tracks if isinstance(t.disc_number, int) and t.disc_number > 0
    }
    return TidalAlbum(
        id=str(data.get("id") or ""),
        title=str(data.get("title") or ""),
        artist=artist,
        album_artist=artist,
        year=year,
        track_total=total,
        cover_id=cover_id,
        tracks=tuple(tracks),
        disc_total=len(disc_numbers) or meta_discs or (1 if tracks else 0),
    )


class TidalApi:
    """Small async client for the two Tidal endpoints resolution needs."""

    def __init__(
        self,
        auth: TidalAuth,
        http: httpx.AsyncClient,
        *,
        bin_path: Callable[[], Path | None] | None = None,
        tiddl_dir: Path | None = None,
        country: str | None = None,
        proxy: str | None = None,
        refresh_timeout: float = 60.0,
    ) -> None:
        self.auth = auth
        self.http = http
        self.country_override = country.upper() if country else None
        self._bin_path = bin_path
        self._tiddl_dir = tiddl_dir or auth.dir
        self._proxy = proxy
        self._refresh_timeout = refresh_timeout
        self._refreshing: asyncio.Lock = asyncio.Lock()
        self._refresh_failed_at: float | None = None

    # -- token / refresh ------------------------------------------------------

    async def refresh_if_needed(self, force: bool = False) -> bool:
        """Ask tiddl to refresh the session (tiddl owns auth.json)."""
        async with self._refreshing:
            return await self._refresh_locked(force)

    async def ensure_fresh(self, within: float = 900.0) -> bool:
        """Refresh the session before it gets close to expiry.

        ``tiddl download`` refreshes by itself when under 10 minutes remain, so two
        downloads starting together near expiry would race on the same refresh token
        and rewrite ``auth.json`` at once. Refreshing here, under the same lock as
        :meth:`refresh_if_needed`, leaves every spawned tiddl a token it will not
        try to refresh.
        """
        async with self._refreshing:
            state = self.auth.state()
            session = state.session
            if session is None or not session.has_refresh:
                return state.status == "signed_in"
            if not session.expired() and session.expires_at - time.time() >= within:
                return True
            return await self._refresh_locked(True)

    async def _refresh_locked(self, force: bool) -> bool:
        """Refresh the token; the caller holds ``self._refreshing``."""
        state = self.auth.state()
        if state.status == "signed_in" and not force:
            self._refresh_failed_at = None
            return True
        if (
            self._refresh_failed_at is not None
            and not force
            and time.monotonic() - self._refresh_failed_at < 60.0
        ):
            return False
        if state.session is None or not state.session.has_refresh:
            return False
        binary = self._bin_path() if self._bin_path else None
        if binary is None:
            return False
        env = dict(os.environ)
        env["TIDDL_PATH"] = str(self._tiddl_dir)
        env.update(_proxy_env(self._proxy))
        args = [str(binary), "auth", "refresh"]
        if force:
            args.append("--force")
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=self._refresh_timeout)
            if proc.returncode not in (0, None):
                proc.kill()
                await proc.wait()
                log.warning("tiddl auth refresh failed (exit %s)", proc.returncode)
                self._refresh_failed_at = time.monotonic()
                return False
        except OSError as exc:
            log.warning("Could not run tiddl auth refresh: %s", exc)
            self._refresh_failed_at = time.monotonic()
            return False
        self.auth._stamp = None  # force a reload of the rewritten auth.json
        ok = self.auth.state().status == "signed_in"
        self._refresh_failed_at = None if ok else time.monotonic()
        return ok

    async def _token_and_country(self) -> tuple[str, str]:
        state = self.auth.state()
        if state.status == "expired" and await self.refresh_if_needed():
            state = self.auth.state()
        if state.status != "signed_in" or state.session is None:
            detail = state.detail or "Tidal is not signed in — run tiddl auth login"
            raise TidalUnauthorized(detail, status=401 if state.status == "expired" else None)
        country = self.country_override or self.auth.country()
        return state.session.token, country

    async def _get_json(
        self,
        url: str,
        params: dict[str, Any],
        *,
        accept: str = "application/json",
        retry_auth: bool = True,
    ) -> dict[str, Any]:
        token, _ = await self._token_and_country()
        headers = {"Authorization": f"Bearer {token}", "Accept": accept}
        try:
            resp = await self.http.get(url, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise TidalError(f"Tidal unreachable: {exc.__class__.__name__}") from exc
        if resp.status_code == 401 and retry_auth:
            if await self.refresh_if_needed(force=True):
                return await self._get_json(url, params, accept=accept, retry_auth=False)
            raise TidalUnauthorized("Tidal session rejected — run tiddl auth login", status=401)
        if resp.status_code == 429 or (resp.status_code == 403 and "abuse" in resp.text.casefold()):
            raise TidalRateLimited("Tidal is rate limiting requests (429)", status=resp.status_code)
        if resp.status_code == 403:
            raise TidalUnauthorized("Tidal refused the request (403)", status=403)
        if resp.status_code == 404:
            raise TidalUnavailable("Tidal track not found (404)", status=404)
        if resp.status_code >= 400:
            raise TidalError(f"Tidal API error {resp.status_code}", status=resp.status_code)
        try:
            data = resp.json()
        except ValueError as exc:
            raise TidalError("Tidal returned a non-JSON response") from exc
        if not isinstance(data, dict):
            raise TidalError("Tidal returned an unexpected response")
        return data

    # -- endpoints --------------------------------------------------------------

    async def track(self, track_id: str) -> TidalTrack | None:
        _, country = await self._token_and_country()
        try:
            data = await self._get_json(f"{API_V1}/tracks/{track_id}", {"countryCode": country})
        except TidalUnavailable:
            return None
        return _track_from_v1(data)

    async def by_isrc(self, isrc: str) -> list[TidalTrack]:
        """Tidal v2 filter[isrc] lookup, then load each track's details."""
        _, country = await self._token_and_country()
        data = await self._get_json(
            f"{API_V2}/tracks",
            {"filter[isrc]": isrc, "countryCode": country},
            accept="application/vnd.api+json",
        )
        items = data.get("data")
        if not isinstance(items, list):
            return []
        tracks: list[TidalTrack] = []
        for item in items[:10]:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            detail = await self.track(str(item["id"]))
            if detail is not None:
                tracks.append(detail)
        return tracks

    async def search(self, query: str, limit: int = 15) -> list[TidalTrack]:
        _, country = await self._token_and_country()
        data = await self._get_json(
            f"{API_V1}/search",
            {"query": query, "limit": limit, "types": "TRACKS", "countryCode": country},
        )
        block = data.get("tracks")
        items = block.get("items") if isinstance(block, dict) else None
        if not isinstance(items, list):
            return []
        tracks = [_track_from_v1(item) for item in items if isinstance(item, dict)]
        return [t for t in tracks if t.id][:limit]

    async def search_catalog(self, query: str, *, limit: int = 25, offset: int = 0) -> TidalCatalog:
        """Free-text search for the Search tab: one request, tracks and albums."""
        _, country = await self._token_and_country()
        data = await self._get_json(
            f"{API_V1}/search",
            {
                "query": query,
                "limit": limit,
                "offset": offset,
                "types": "TRACKS,ALBUMS",
                "countryCode": country,
            },
        )
        tracks, tracks_total = _search_block(data, "tracks")
        albums, albums_total = _search_block(data, "albums")
        return TidalCatalog(
            tracks=tuple(_track_from_v1(item) for item in tracks),
            albums=tuple(_album_from_v1(item) for item in albums),
            tracks_total=tracks_total,
            albums_total=albums_total,
        )

    async def album(self, album_id: str) -> TidalAlbum | None:
        """Load a release with its track list (album, EP or single).

        ``/v1/albums/{id}`` carries the release metadata only; the tracks live at
        ``/v1/albums/{id}/items`` as ``{item: <track>, type: "track"}`` pages.
        """
        _, country = await self._token_and_country()
        try:
            data = await self._get_json(f"{API_V1}/albums/{album_id}", {"countryCode": country})
        except TidalUnavailable:
            return None
        items: list[Any] = []
        offset = 0
        for _ in range(_ALBUM_ITEMS_MAX_PAGES):
            try:
                page = await self._get_json(
                    f"{API_V1}/albums/{album_id}/items",
                    {
                        "countryCode": country,
                        "limit": _ALBUM_ITEMS_LIMIT,
                        "offset": offset,
                    },
                )
            except TidalUnavailable:
                log.warning("Tidal album items unavailable for album %s", album_id)
                break
            page_items = page.get("items")
            if not isinstance(page_items, list) or not page_items:
                break
            items.extend(page_items)
            offset += len(page_items)
            total = page.get("totalNumberOfItems")
            if isinstance(total, int) and offset >= total:
                break
            if len(page_items) < _ALBUM_ITEMS_LIMIT:
                break
        if not items:
            log.warning("Tidal album %s returned no track items", album_id)
        parsed = _album_from_v1(data, items)
        return parsed if parsed.id else None

    async def ping(self) -> None:
        """A cheap authenticated call used by the Setup 'Test connection' button."""
        await self.search("a", limit=1)

    async def subscription(self) -> dict[str, Any]:
        """Account plan / highest quality (best effort, used by the format menu)."""
        _, country = await self._token_and_country()
        session = self.auth.session()
        if session is None:
            return {}
        return await self._get_json(
            f"{API_V1}/users/{session.user_id}/subscription", {"countryCode": country}
        )


# -- resolution ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TidalMatch:
    provider_id: str
    method: str  # isrc | exact | fuzzy
    score: float
    track: TidalTrack

    @property
    def label(self) -> str:
        return self.track.label


@dataclass(frozen=True, slots=True)
class TidalAlternative:
    track: TidalTrack
    same_recording: bool
    reason: str


@dataclass(frozen=True, slots=True)
class RejectedCandidate:
    """A Tidal candidate that was considered and refused, and why."""

    track: TidalTrack
    reason: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ResolveOutcome:
    status: Literal["matched", "not_found", "no_match", "already_in_library"]
    match: TidalMatch | None = None
    reason: str = ""
    rejected: tuple[RejectedCandidate, ...] = ()


def _within_duration(duration_ms: int | None, duration_s: int | None, tol: float) -> bool:
    if duration_ms is None or duration_s is None:
        return True
    return abs(duration_ms / 1000 - duration_s) <= tol


def _duration_conflict_detail(duration_ms: int | None, duration_s: int | None) -> str:
    if duration_ms is None or duration_s is None:
        return ""
    spotify_s = duration_ms / 1000
    return f"Tidal {duration_s}s vs Spotify {spotify_s:.1f}s ({duration_s - spotify_s:+.1f}s)"


class TidalResolver:
    """Resolve a Spotify track to one confident Tidal track, using the Matcher."""

    def __init__(
        self,
        api: TidalApi,
        config: MatcherConfig | None = None,
        *,
        library_has: Callable[[Track], Awaitable[bool]] | None = None,
    ) -> None:
        self.api = api
        self.config = config or MatcherConfig()
        self.library_has = library_has

    @staticmethod
    def _source_track(track: Track) -> SourceTrack:
        artists = tuple(str(a) for a in (track.artists or []) if a)
        return SourceTrack(
            source_id=track.source_id,
            title=track.title,
            artists=artists,
            album=track.album or "",
            duration_ms=track.duration_ms,
            isrc=track.isrc or None,
            track_number=track.track_number,
            disc_number=track.disc_number,
            url=track.url,
            album_artist=track.album_artist or "",
            album_date=track.album_date,
            album_total=track.album_total,
        )

    async def resolve(self, track: Track) -> ResolveOutcome:
        if self.library_has is not None and await self.library_has(track):
            return ResolveOutcome("already_in_library", reason="Already in the library")
        source = self._source_track(track)
        src_isrc = (track.isrc or "").strip().upper()
        rejected: list[RejectedCandidate] = []
        # Sanity checks only need the config, not an index.
        checker = Matcher(LibraryIndex(()), self.config)

        if src_isrc:
            try:
                hits = await self.api.by_isrc(src_isrc)
            except (TidalRateLimited, TidalUnauthorized):
                raise
            except TidalError as exc:
                # A malformed ISRC or a v2 hiccup should not block the title+artist search.
                log.info("Tidal ISRC lookup failed (%s); trying search", exc)
                hits = []
            isrc_hits = [t for t in hits if (t.isrc or "").strip().upper() == src_isrc]
            if isrc_hits:
                # An ISRC can collide with an unrelated track: never trust the code alone.
                sane: list[TidalTrack] = []
                for t in isrc_hits:
                    if t.atmos_only:
                        log.info(
                            "Tidal ISRC %s hit %s (%r) rejected: Dolby Atmos only",
                            src_isrc,
                            t.id,
                            t.title,
                        )
                        rejected.append(RejectedCandidate(t, "atmos_only", "Dolby Atmos only"))
                        continue
                    problem = checker.isrc_sanity_problem(source, t.as_library_track())
                    if problem:
                        log.info(
                            "Tidal ISRC %s hit %s (%r) rejected: %s",
                            src_isrc,
                            t.id,
                            t.title,
                            problem,
                        )
                        rejected.append(RejectedCandidate(t, "isrc_conflict", problem))
                    elif not _within_duration(
                        track.duration_ms, t.duration_s, self.config.exact_duration_tolerance_s
                    ):
                        detail = _duration_conflict_detail(track.duration_ms, t.duration_s)
                        log.info(
                            "Tidal ISRC %s hit %s (%r) rejected: length differs (%s)",
                            src_isrc,
                            t.id,
                            t.title,
                            detail,
                        )
                        rejected.append(RejectedCandidate(t, "isrc_length_conflict", detail))
                    else:
                        sane.append(t)
                if sane:
                    index = LibraryIndex(t.as_library_track() for t in sane)
                    result = Matcher(index, self.config).match(source)
                    chosen = (
                        next(
                            (
                                t
                                for t in sane
                                if result.matched
                                and result.track is not None
                                and t.id == result.track.target_id
                            ),
                            None,
                        )
                        if result.matched
                        else None
                    )
                    if chosen is not None and not chosen.streamable:
                        # Prefer a streamable copy of the same recording when Tidal flags one not.
                        streamable = [t for t in sane if t.streamable]
                        if streamable:
                            r2 = Matcher(
                                LibraryIndex(t.as_library_track() for t in streamable),
                                self.config,
                            ).match(source)
                            if r2.matched and r2.track is not None:
                                chosen = next(t for t in streamable if t.id == r2.track.target_id)
                                result = r2
                    if (
                        chosen is not None
                        and result.matched
                        and result.method == MatchMethod.ISRC
                        and result.track is not None
                    ):
                        return ResolveOutcome(
                            "matched",
                            TidalMatch(chosen.id, "isrc", 100.0, chosen),
                            rejected=tuple(rejected),
                        )

        query_parts = [track.title, source.primary_artist]
        query = " ".join(p for p in query_parts if p).strip()
        candidates = await self.api.search(query, limit=15) if query else []
        if not candidates and source.primary_artist:
            candidates = await self.api.search(track.title, limit=15)
        if not candidates:
            return ResolveOutcome(
                "not_found", reason="No Tidal search results", rejected=tuple(rejected)
            )
        # tiddl cannot fetch Dolby Atmos-only tracks (it skips them), so never pick one.
        seen = {r.track.id for r in rejected}
        playable: list[TidalTrack] = []
        for t in candidates:
            if t.atmos_only:
                if t.id not in seen:
                    seen.add(t.id)
                    log.info("Tidal search hit %s (%r) rejected: Dolby Atmos only", t.id, t.title)
                    rejected.append(RejectedCandidate(t, "atmos_only", "Dolby Atmos only"))
                continue
            playable.append(t)
        candidates = playable
        if not candidates:
            return ResolveOutcome(
                "no_match",
                reason="only Dolby Atmos-only Tidal candidates",
                rejected=tuple(rejected),
            )
        if src_isrc:
            # The matcher's ISRC step would otherwise re-accept a colliding or
            # length-mismatched search hit that the ISRC lookup already refused.
            sane_candidates: list[TidalTrack] = []
            blocked_conflict = blocked_length = False
            for t in candidates:
                if (t.isrc or "").strip().upper() == src_isrc:
                    problem = checker.isrc_sanity_problem(source, t.as_library_track())
                    if problem:
                        blocked_conflict = True
                        if t.id not in seen:
                            seen.add(t.id)
                            rejected.append(RejectedCandidate(t, "isrc_conflict", problem))
                        continue
                    if not _within_duration(
                        track.duration_ms, t.duration_s, self.config.exact_duration_tolerance_s
                    ):
                        blocked_length = True
                        if t.id not in seen:
                            seen.add(t.id)
                            detail = _duration_conflict_detail(track.duration_ms, t.duration_s)
                            log.info(
                                "Tidal search hit %s (%r) rejected: ISRC length differs (%s)",
                                t.id,
                                t.title,
                                detail,
                            )
                            rejected.append(RejectedCandidate(t, "isrc_length_conflict", detail))
                        continue
                sane_candidates.append(t)
            candidates = sane_candidates
            if not candidates:
                if blocked_length and blocked_conflict:
                    reason = "only ISRC-conflicting or length-conflicting Tidal candidates"
                elif blocked_length:
                    reason = "only ISRC-length-conflicting Tidal candidates"
                else:
                    reason = "only ISRC-conflicting Tidal candidates"
                return ResolveOutcome("no_match", reason=reason, rejected=tuple(rejected))

        index = LibraryIndex(t.as_library_track() for t in candidates)
        result = Matcher(index, self.config).match(source)
        if result.matched and result.track is not None:
            chosen = next(t for t in candidates if t.id == result.track.target_id)
            if not chosen.streamable:
                # Never pick a flagged copy when a streamable equivalent passes the rules.
                streamable = [t for t in candidates if t.streamable]
                if streamable:
                    r2 = Matcher(
                        LibraryIndex(t.as_library_track() for t in streamable), self.config
                    ).match(source)
                    if r2.matched and r2.track is not None:
                        chosen = next(t for t in streamable if t.id == r2.track.target_id)
                        result = r2
            if result.method == MatchMethod.ISRC:
                method = "isrc"
            elif result.method == MatchMethod.EXACT:
                method = "exact"
            else:
                method = "fuzzy"
            return ResolveOutcome(
                "matched",
                TidalMatch(chosen.id, method, float(result.score), chosen),
                rejected=tuple(rejected),
            )
        reason = result.reason or "no confident match"
        seen = {r.track.id for r in rejected}
        by_id = {t.id: t for t in candidates}
        for candidate in result.candidates:
            rejected_track = by_id.get(candidate.track.target_id)
            if rejected_track is None or rejected_track.id in seen:
                continue
            seen.add(rejected_track.id)
            rejected.append(RejectedCandidate(rejected_track, candidate.reason or reason))
        return ResolveOutcome("no_match", reason=reason, rejected=tuple(rejected))

    async def alternatives(
        self, track: Track, exclude_ids: set[str] | None = None
    ) -> list[TidalAlternative]:
        """Other Tidal candidates worth offering after the chosen copy cannot be fetched.

        ``same_recording`` is True only for the same ISRC within the exact duration
        tolerance (safe to switch to silently). Everything else is another edition
        (longer, live/remaster/remix, different ISRC) and needs a person to choose.
        """
        exclude = {i for i in (exclude_ids or set()) if i}
        source = self._source_track(track)
        src_isrc = (track.isrc or "").strip().upper()
        checker = Matcher(LibraryIndex(()), self.config)
        pool: list[TidalTrack] = []
        seen: set[str] = set(exclude)

        def add(items: list[TidalTrack]) -> None:
            for t in items:
                if not t.id or t.id in seen or t.atmos_only:
                    continue
                seen.add(t.id)
                pool.append(t)

        if src_isrc:
            try:
                add(await self.api.by_isrc(src_isrc))
            except (TidalRateLimited, TidalUnauthorized):
                raise
            except TidalError:
                pass
        query = " ".join(p for p in (track.title, source.primary_artist) if p).strip()
        try:
            found = await self.api.search(query, limit=15) if query else []
            if not found and source.primary_artist:
                found = await self.api.search(track.title, limit=15)
            add(found)
        except (TidalRateLimited, TidalUnauthorized):
            raise
        except TidalError:
            pass

        src_base = " ".join(
            w for w in clean_title(track.title).split() if w not in version_words(track.title)
        )
        src_artists = artist_keys(source.artists)
        out: list[TidalAlternative] = []
        for t in pool:
            cand_base = " ".join(
                w for w in clean_title(t.title).split() if w not in version_words(t.title)
            )
            title_sim = max(
                fuzz.ratio(src_base, cand_base), fuzz.token_sort_ratio(src_base, cand_base)
            )
            cand_artists = artist_keys(t.artists)
            artist_sim = max(
                (fuzz.token_sort_ratio(a, b) for a in src_artists for b in cand_artists),
                default=0.0,
            )
            if title_sim < self.config.fuzzy_min_score or artist_sim < self.config.fuzzy_min_artist:
                continue
            same_isrc = bool(src_isrc) and (t.isrc or "").strip().upper() == src_isrc
            within = _within_duration(
                track.duration_ms, t.duration_s, self.config.exact_duration_tolerance_s
            )
            sanity = checker.isrc_sanity_problem(source, t.as_library_track())
            if same_isrc and not sanity and within:
                out.append(TidalAlternative(t, True, "same ISRC"))
                continue
            reasons: list[str] = []
            if t.duration_s is not None and track.duration_ms is not None:
                diff = t.duration_s - track.duration_ms / 1000.0
                if abs(diff) > self.config.exact_duration_tolerance_s:
                    reasons.append(f"{diff:+.0f} s")
            extra_versions = version_words(t.title) - version_words(track.title)
            if extra_versions:
                reasons.append(" ".join(sorted(extra_versions)).title().replace("Rmx", "Remix"))
            if not reasons:
                if sanity:
                    reasons.append(sanity)
                elif not same_isrc and t.isrc:
                    reasons.append("different ISRC")
                else:
                    reasons.append("another edition")
            out.append(TidalAlternative(t, False, ", ".join(reasons)))
        out.sort(key=lambda a: (not a.same_recording, a.reason))
        return out

    async def releases_for(
        self,
        track: Track,
        matched: TidalTrack | None = None,
        *,
        limit: int = 8,
    ) -> list[TidalAlbum]:
        """Every release this recording appears on, with its full track list.

        Built from the matched copy plus other Tidal copies of the same recording
        (same ISRC) and a title+artist search, so a track matched on a compilation
        can also be filled from its studio album.
        """
        source = self._source_track(track)
        src_isrc = (track.isrc or "").strip().upper()
        checker = Matcher(LibraryIndex(()), self.config)
        album_ids: list[str] = []

        def want(album_id: str | None) -> None:
            if album_id and album_id not in album_ids and len(album_ids) < limit:
                album_ids.append(album_id)

        if matched is not None:
            want(matched.album_id)
        if src_isrc:
            try:
                for hit in await self.api.by_isrc(src_isrc):
                    if hit.atmos_only:
                        continue
                    if checker.isrc_sanity_problem(source, hit.as_library_track()):
                        continue
                    want(hit.album_id)
            except (TidalRateLimited, TidalUnauthorized):
                raise
            except TidalError:
                pass
        query = " ".join(p for p in (track.title, source.primary_artist) if p).strip()
        try:
            found = await self.api.search(query, limit=15) if query else []
        except (TidalRateLimited, TidalUnauthorized):
            raise
        except TidalError:
            found = []
        src_base = clean_title(track.title)
        src_artists = artist_keys(source.artists)
        for hit in found:
            if not hit.album_id or hit.atmos_only:
                continue
            if clean_title(hit.title) != src_base:
                continue
            if src_artists and not (artist_keys(hit.artists) & src_artists):
                continue
            want(hit.album_id)

        albums: list[TidalAlbum] = []
        seen: set[str] = {a.id for a in albums}
        for album_id in album_ids:
            if album_id in seen:
                continue
            try:
                album = await self.api.album(album_id)
            except (TidalRateLimited, TidalUnauthorized):
                raise
            except TidalError:
                album = None
            if album is not None and album.id not in seen:
                seen.add(album.id)
                albums.append(album)
        return albums


# -- fetch and verification ----------------------------------------------------


@dataclass(frozen=True, slots=True)
class TidalStatus:
    status: Literal["ready", "not_signed_in", "expired", "missing_binary"]
    configured: bool
    signed_in: bool
    expired: bool
    binary: bool
    account: str | None = None
    country: str | None = None
    detail: str = ""
    expires_at: datetime | None = None
    last_refreshed_at: datetime | None = None
    refresh_available: bool = False

    @property
    def healthy(self) -> bool:
        return self.status == "ready"


@dataclass(frozen=True, slots=True)
class TidalLoginState:
    """State of an in-app Tidal device-code login (never holds a token)."""

    state: Literal["idle", "pending", "done", "failed", "cancelled", "expired"]
    url: str | None = None
    code: str | None = None
    detail: str = ""
    started_at: datetime | None = None


class TidalDeviceLogin:
    """Runs ``tiddl auth login`` and exposes only the link.tidal.com URL/code.

    The token is written by tiddl into ``$TIDDL_PATH/auth.json``; nothing here
    reads or exposes it. Only one login process runs at a time.
    """

    TIMEOUT_S = 600.0
    _URL_RE = re.compile(r"https?://link\.tidal\.com/([A-Za-z0-9_-]+)")

    def __init__(self, auth: TidalAuth, tiddl_dir: Path, proxy: str | None = None) -> None:
        self.auth = auth
        self.tiddl_dir = tiddl_dir
        self.proxy = proxy
        self._state = TidalLoginState("idle")
        self._task: asyncio.Task[None] | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()

    def state(self) -> TidalLoginState:
        return self._state

    async def start(self, binary: Path) -> TidalLoginState:
        async with self._lock:
            if self._task is not None and not self._task.done():
                return self._state
            self._state = TidalLoginState(
                "pending",
                detail="Starting Tidal sign-in…",
                started_at=datetime.now(UTC),
            )
            self._task = asyncio.create_task(self._run(binary), name="tidal-login")
        # Give the CLI a moment to print the link so the first response has it.
        for _ in range(40):
            if self._state.url is not None or self._state.state != "pending":
                break
            await asyncio.sleep(0.05)
        return self._state

    async def cancel(self) -> TidalLoginState:
        async with self._lock:
            proc = self._proc
            task = self._task
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if self._state.state == "pending":
            self._state = TidalLoginState(
                "cancelled", detail="Tidal sign-in cancelled", started_at=self._state.started_at
            )
        return self._state

    async def close(self) -> None:
        await self.cancel()

    def _make_login_dir(self) -> Path:
        """An empty TIDDL_PATH for the device flow.

        ``tiddl auth login`` answers "Already logged in." and exits 0 when
        ``auth.json`` already exists, which would skip the device code entirely.
        Running the flow in a clean directory always starts a real login; the
        new token is installed over the working one only after it succeeds.
        """
        self.tiddl_dir.mkdir(parents=True, exist_ok=True)
        return Path(tempfile.mkdtemp(prefix=".login-", dir=self.tiddl_dir))

    def _install_auth(self, login_dir: Path) -> bool:
        new_auth = login_dir / "auth.json"
        if TidalAuth(login_dir).state().status != "signed_in":
            return False
        target = self.tiddl_dir / "auth.json"
        backup = login_dir / "auth.json.previous"
        had_old = target.exists()
        if had_old:
            shutil.copy2(target, backup)
        with contextlib.suppress(OSError):
            os.chmod(new_auth, 0o600)
        os.replace(new_auth, target)
        self.auth._stamp = None
        if self.auth.state().status == "signed_in":
            return True
        # Put the working token back; the caller reports the login as failed.
        if had_old and backup.exists():
            with contextlib.suppress(OSError):
                os.replace(backup, target)
            self.auth._stamp = None
        return False

    async def _run(self, binary: Path) -> None:
        try:
            login_dir = self._make_login_dir()
        except OSError as exc:
            self._state = TidalLoginState(
                "failed",
                detail=f"Could not prepare Tidal sign-in: {exc.__class__.__name__}",
                started_at=self._state.started_at,
            )
            return
        try:
            await self._run_flow(binary, login_dir)
        finally:
            shutil.rmtree(login_dir, True)

    async def _run_flow(self, binary: Path, login_dir: Path) -> None:
        env = dict(os.environ)
        env["TIDDL_PATH"] = str(login_dir)
        env.update(_proxy_env(self.proxy))
        try:
            proc = await asyncio.create_subprocess_exec(
                str(binary),
                "auth",
                "login",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
        except OSError as exc:
            self._state = TidalLoginState(
                "failed",
                detail=f"Could not start tiddl auth login: {exc.__class__.__name__}",
                started_at=self._state.started_at,
            )
            return
        self._proc = proc
        stdout = proc.stdout
        assert stdout is not None

        async def read_output() -> None:
            while True:
                raw = await stdout.readline()
                if not raw:
                    return
                if self._state.url is None:
                    match = self._URL_RE.search(raw.decode(errors="replace"))
                    if match:
                        self._state = TidalLoginState(
                            "pending",
                            url=match.group(0),
                            code=match.group(1),
                            detail="Open the link and finish signing in on Tidal",
                            started_at=self._state.started_at,
                        )

        reader = asyncio.create_task(read_output())
        timed_out = False
        try:
            try:
                await asyncio.wait_for(proc.wait(), timeout=self.TIMEOUT_S)
            except TimeoutError:
                timed_out = True
                proc.kill()
                await proc.wait()
        except asyncio.CancelledError:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()
            raise
        finally:
            reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await reader
            self._proc = None

        if timed_out:
            self._state = TidalLoginState(
                "expired",
                url=self._state.url,
                code=self._state.code,
                detail="Tidal sign-in timed out — start again",
                started_at=self._state.started_at,
            )
            return
        new_state = TidalAuth(login_dir).state()
        if new_state.status == "signed_in":
            try:
                installed = self._install_auth(login_dir)
            except OSError as exc:
                self._state = TidalLoginState(
                    "failed",
                    detail=f"Could not save the Tidal session: {exc.__class__.__name__}",
                    started_at=self._state.started_at,
                )
                return
            if installed:
                self._state = TidalLoginState(
                    "done", detail="Signed in to Tidal", started_at=self._state.started_at
                )
                return
        if proc.returncode == 0:
            self._state = TidalLoginState(
                "failed",
                detail="tiddl finished without a usable Tidal session",
                started_at=self._state.started_at,
            )
        else:
            self._state = TidalLoginState(
                "failed",
                detail=f"Tidal sign-in failed (tiddl exit {proc.returncode})",
                started_at=self._state.started_at,
            )


@dataclass(frozen=True, slots=True)
class TidalDownload:
    status: Literal[
        "done",
        "no_flac",
        "not_found",
        "not_streamable",
        "no_match",
        "rate_limited",
        "auth_error",
        "failed",
    ]
    reason: str = ""
    path: Path | None = None
    bytes_done: int | None = None
    got_isrc: str | None = None
    expected_isrc: str | None = None
    duration_s: float | None = None
    sample_rate: int | None = None
    bits: int | None = None


ProgressCallback = Callable[[int, int | None, int | None], Awaitable[None]]


class TidalFetcher:
    """Tiddl subprocess downloads with FLAC-only and tag verification."""

    def __init__(
        self,
        settings: Settings,
        http: httpx.AsyncClient | None = None,
        *,
        auth: TidalAuth | None = None,
        api: TidalApi | None = None,
        resolver: TidalResolver | None = None,
        bin_path: Path | None = None,
    ) -> None:
        self.settings = settings
        self.dir = settings.tiddl_dir
        self._bin_override = bin_path or settings.tiddl_bin
        owned = http is None
        self._owns_http = owned
        self.http = (
            http
            if http is not None
            else httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, connect=10.0),
                proxy=settings.download_proxy or None,
            )
        )
        self.auth = auth or TidalAuth(self.dir)
        self.api = api or TidalApi(
            self.auth,
            self.http,
            bin_path=self.binary_path,
            tiddl_dir=self.dir,
            country=settings.tidal_country,
            proxy=settings.download_proxy,
        )
        self.resolver = resolver or TidalResolver(
            self.api, MatcherConfig(fuzzy_min_score=settings.fuzzy_min_score)
        )
        self.login = TidalDeviceLogin(self.auth, self.dir, settings.download_proxy)
        self._qualities_cache: tuple[float, int, list[QualityOption]] | None = None

    async def close(self) -> None:
        await self.login.close()
        if self._owns_http:
            await self.http.aclose()

    # -- availability -----------------------------------------------------------

    def binary_path(self) -> Path | None:
        if self._bin_override is not None:
            path = Path(self._bin_override)
            return path if path.is_file() else None
        found = shutil.which("tiddl")
        return Path(found) if found else None

    def configured(self) -> bool:
        return self.binary_path() is not None and self.auth.session() is not None

    def _status_from_state(
        self,
        state: TidalAuthState,
        binary: Path | None,
        *,
        detail: str | None = None,
    ) -> TidalStatus:
        session = state.session
        account = session.user_id if session else None
        country = None
        if session is not None and session.country_code:
            country = session.country_code
        if self.settings.tidal_country:
            country = self.settings.tidal_country.upper()
        expires_at = (
            datetime.fromtimestamp(session.expires_at, tz=UTC)
            if session is not None and session.expires_at
            else None
        )
        last_refreshed = self.auth.last_refreshed_at()
        refresh_available = bool(session is not None and session.has_refresh)
        if binary is None:
            return TidalStatus(
                "missing_binary",
                False,
                state.status != "not_signed_in",
                False,
                False,
                account,
                country,
                "tiddl binary not found in the container",
                expires_at,
                last_refreshed,
                refresh_available,
            )
        if state.status == "not_signed_in":
            return TidalStatus(
                "not_signed_in",
                False,
                False,
                False,
                True,
                None,
                country,
                "Not signed in — use Sign in to Tidal in Setup",
                None,
                last_refreshed,
                False,
            )
        if state.status == "expired":
            return TidalStatus(
                "expired",
                True,
                False,
                True,
                True,
                account,
                country,
                detail or "Session expired and could not be refreshed — sign in to Tidal again",
                expires_at,
                last_refreshed,
                refresh_available,
            )
        return TidalStatus(
            "ready",
            True,
            True,
            False,
            True,
            account,
            country,
            detail or f"Signed in as user {account}" + (f", {country}" if country else ""),
            expires_at,
            last_refreshed,
            refresh_available,
        )

    async def status(self) -> TidalStatus:
        binary = self.binary_path()
        state = self.auth.state()
        if (
            binary is not None
            and state.status == "expired"
            and state.session is not None
            and state.session.has_refresh
        ):
            # Access tokens last a few hours; refresh before calling it expired.
            refreshed = await self.api.refresh_if_needed()
            state = self.auth.state()
            if not refreshed and state.status == "expired":
                return self._status_from_state(
                    state,
                    binary,
                    detail="Session expired and refresh failed — sign in to Tidal again",
                )
        return self._status_from_state(state, binary)

    async def qualities(self) -> list[QualityOption]:
        """Formats this account can fetch; declared list is the fallback.

        Best effort: asks Tidal for the account's subscription and marks the
        hi-res option unavailable unless the plan includes HiFi Plus / HI_RES.
        """
        declared = declared_qualities("tidal")
        if self.binary_path() is None or self.auth.session() is None:
            return declared
        now = time.monotonic()
        try:
            auth_stamp = self.auth.path.stat().st_mtime_ns
        except OSError:
            auth_stamp = 0
        if self._qualities_cache is not None:
            cached_at, cached_stamp, cached_options = self._qualities_cache
            if cached_stamp == auth_stamp and now - cached_at < 300.0:
                return list(cached_options)
        try:
            data = await self.api.subscription()
        except Exception:
            return declared
        highest = str(data.get("highestSoundQuality") or "").upper()
        status = str(data.get("status") or "").upper()
        premium = bool(data.get("premiumAccess"))
        if not highest and not status:
            return declared
        active = status == "ACTIVE" or premium
        hi_res = any(key in highest for key in ("HI_RES", "HI_RES_LOSSLESS", "MASTER"))
        lossless = hi_res or "LOSSLESS" in highest
        out: list[QualityOption] = []
        for option in declared:
            if option.id == "high":
                out.append(
                    QualityOption(
                        option.id,
                        option.label,
                        option.note,
                        available=lossless if active else None,
                    )
                )
            elif option.id == "max":
                out.append(
                    QualityOption(
                        option.id,
                        option.label,
                        option.note + ("" if hi_res else " (account plan does not include it)")
                        if active
                        else option.note,
                        available=hi_res if active else False,
                    )
                )
            else:
                out.append(option)
        self._qualities_cache = (now, auth_stamp, list(out))
        return out

    async def start_login(self) -> TidalLoginState:
        binary = self.binary_path()
        if binary is None:
            return TidalLoginState("failed", detail="tiddl binary not found in the container")
        return await self.login.start(binary)

    def login_state(self) -> TidalLoginState:
        return self.login.state()

    async def cancel_login(self) -> TidalLoginState:
        return await self.login.cancel()

    async def test_connection(self) -> tuple[bool, TidalStatus, str]:
        status = await self.status()
        if status.status == "not_signed_in" or status.status == "missing_binary":
            return False, status, status.detail
        if status.status == "expired":
            if not await self.api.refresh_if_needed():
                return False, status, status.detail
            status = await self.status()
        try:
            await self.api.ping()
        except TidalError as exc:
            updated = await self.status()
            return False, updated, str(exc)
        return True, status, f"Connected to Tidal as user {status.account} ({status.country})"

    # -- resolve / download ------------------------------------------------------

    async def resolve(self, track: Track) -> ResolveOutcome:
        return await self.resolver.resolve(track)

    async def alternatives(
        self, track: Track, exclude_ids: set[str] | None = None
    ) -> list[TidalAlternative]:
        return await self.resolver.alternatives(track, exclude_ids)

    async def track(self, track_id: str) -> TidalTrack | None:
        return await self.api.track(track_id)

    async def album(self, album_id: str) -> TidalAlbum | None:
        return await self.api.album(album_id)

    async def releases_for(
        self, track: Track, matched: TidalTrack | None = None, *, limit: int = 8
    ) -> list[TidalAlbum]:
        return await self.resolver.releases_for(track, matched, limit=limit)

    async def download(
        self,
        track: Track,
        match: TidalMatch,
        quality: str,
        staging_dir: Path,
        on_progress: ProgressCallback | None = None,
    ) -> TidalDownload:
        binary = self.binary_path()
        if binary is None:
            return TidalDownload("failed", "tiddl binary not found")
        # Each tiddl run gets its own config dir: auth.json and config.toml are
        # shared by link, but tiddl's sqlite API cache is per job, so concurrent runs
        # never contend for one cache database.
        home = staging_dir.with_name(staging_dir.name + ".tiddl")
        try:
            await asyncio.to_thread(self._prepare_tiddl_home, home)
            return await self._download_in(
                binary, match, quality, staging_dir, home, track, on_progress
            )
        finally:
            await asyncio.to_thread(shutil.rmtree, home, True)

    def _prepare_tiddl_home(self, home: Path) -> None:
        home.mkdir(parents=True, exist_ok=True)
        for name in ("auth.json", "config.toml"):
            src = (self.dir / name).resolve()
            if src.exists():
                link = home / name
                if not link.exists():
                    link.symlink_to(src)

    async def _download_in(
        self,
        binary: Path,
        match: TidalMatch,
        quality: str,
        staging_dir: Path,
        home: Path,
        track: Track,
        on_progress: ProgressCallback | None,
    ) -> TidalDownload:
        if quality not in TIDAL_QUALITIES:
            quality = "high"
        await asyncio.to_thread(staging_dir.mkdir, parents=True, exist_ok=True)
        # Keep the shared tiddl session away from its own expiry refresh window
        # (10 min): concurrent tiddl processes must not refresh the same token.
        await self.api.ensure_fresh()
        cmd = [
            str(binary),
            "download",
            "-q",
            quality,
            "-p",
            str(staging_dir),
            "--scan-path",
            str(staging_dir),
            "-t",
            "1",
            "-o",
            "{item.artist} - {item.title}",
            "--raise-errors",
            "url",
            f"https://tidal.com/track/{match.provider_id}",
        ]
        env = dict(os.environ)
        env["TIDDL_PATH"] = str(home)
        # tiddl wraps its output at the terminal width; keep each message on one line.
        env["COLUMNS"] = "1000"
        env.update(_proxy_env(self.settings.download_proxy))
        log.info("Tidal download %s (track %s, %s)", track.title, match.provider_id, quality)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )
        except OSError as exc:
            return TidalDownload("failed", f"{exc.__class__.__name__}: {exc}")
        stdout = proc.stdout
        assert stdout is not None
        lines: list[str] = []

        async def read_output() -> None:
            while True:
                raw = await stdout.readline()
                if not raw:
                    return
                line = _ANSI_RE.sub("", raw.decode(errors="replace")).strip()
                if line:
                    lines.append(line)

        est_bitrate = _ESTIMATE_BITRATE.get(quality)
        est_total = (
            est_bitrate * track.duration_ms // 8000 if est_bitrate and track.duration_ms else None
        )

        async def poll_growth() -> None:
            while True:
                await asyncio.sleep(0.5)
                newest = self._newest_file(staging_dir)
                if newest is not None and on_progress is not None:
                    try:
                        size = newest.stat().st_size
                    except OSError:
                        continue
                    await on_progress(size, est_total, est_bitrate)

        reader = asyncio.create_task(read_output())
        poller = asyncio.create_task(poll_growth())
        timed_out = False
        try:
            await asyncio.wait_for(proc.wait(), timeout=self.settings.download_timeout)
        except TimeoutError:
            timed_out = True
            proc.kill()
            await proc.wait()
        finally:
            for task in (reader, poller):
                task.cancel()
            await asyncio.gather(reader, poller, return_exceptions=True)

        text = "\n".join(lines)
        if timed_out:
            return TidalDownload("failed", f"timed out after {self.settings.download_timeout}s")
        if proc.returncode != 0:
            detail = self._last_detail(lines) or f"tiddl exited {proc.returncode}"
            return self._classify_failure(text, detail)

        produced = self._newest_audio(staging_dir)
        if produced is None:
            detail = self._last_detail(lines) or "tiddl finished but produced no file"
            if is_tidal_rate_limit(text):
                return TidalDownload(
                    "rate_limited", self._first_line(text, is_tidal_rate_limit) or detail
                )
            if is_tidal_auth_error(text):
                return TidalDownload("auth_error", detail)
            if is_tidal_not_streamable(text) or "can't stream" in text.casefold():
                return TidalDownload(
                    "not_streamable", "Tidal won't stream this track — licensed elsewhere"
                )
            if is_tidal_unavailable(text):
                return TidalDownload("not_found", "Tidal cannot stream this track")
            return TidalDownload("failed", detail)

        # Format guard: never accept lossy output into a FLAC library.
        audio = self._open_audio(produced)
        if produced.suffix.lower() != ".flac" or not isinstance(audio, FLAC):
            with contextlib.suppress(OSError):
                produced.unlink()
            return TidalDownload(
                "no_flac",
                "Tidal offered AAC/M4A instead of FLAC"
                if produced.suffix.lower() != ".flac"
                else "Tidal output was not FLAC",
            )

        verified = await self._verify_and_tag(track, match, produced, audio)
        if verified.status != "done":
            with contextlib.suppress(OSError):
                produced.unlink()
            return verified
        return verified

    def _classify_failure(self, text: str, detail: str) -> TidalDownload:
        if is_tidal_auth_error(text):
            return TidalDownload(
                "auth_error", self._first_line(text, is_tidal_auth_error) or detail
            )
        if is_tidal_rate_limit(text):
            return TidalDownload(
                "rate_limited", self._first_line(text, is_tidal_rate_limit) or detail
            )
        if is_tidal_not_streamable(text):
            return TidalDownload(
                "not_streamable", "Tidal won't stream this track — licensed elsewhere"
            )
        if is_tidal_unavailable(text):
            return TidalDownload("not_found", "Tidal does not carry this track")
        return TidalDownload("failed", detail)

    @staticmethod
    def _first_line(text: str, matches: Callable[[str], bool]) -> str | None:
        for line in text.splitlines():
            if matches(line):
                return line.strip()[:300]
        return None

    @staticmethod
    def _last_detail(lines: list[str]) -> str:
        useful = [line for line in lines if not line.startswith(_BOX_CHARS)]
        return str(useful[-1])[:500] if useful else ""

    @staticmethod
    def _newest_file(directory: Path) -> Path | None:
        files = [p for p in directory.rglob("*") if p.is_file() and not p.name.startswith(".")]
        return max(files, key=lambda p: p.stat().st_mtime, default=None)

    @staticmethod
    def _newest_audio(directory: Path) -> Path | None:
        from metaphora.acquire.tags import AUDIO_EXTENSIONS

        files = [
            p
            for p in directory.rglob("*")
            if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in AUDIO_EXTENSIONS
        ]
        return max(files, key=lambda p: p.stat().st_mtime, default=None)

    @staticmethod
    def _open_audio(path: Path) -> Any:
        try:
            return mutagen.File(path)
        except Exception:
            return None

    async def _verify_and_tag(
        self, track: Track, match: TidalMatch, path: Path, audio: FLAC
    ) -> TidalDownload:
        """Post-download verification and tag reconciliation before filing."""
        expected = [i for i in (track.isrc, match.track.isrc) if i]
        expected_isrcs = [i.strip().upper() for i in expected]
        info = audio.info
        length = float(getattr(info, "length", 0.0) or 0.0)
        sample_rate = int(getattr(info, "sample_rate", 0) or 0)
        bits = int(getattr(info, "bits_per_sample", 0) or 0)

        def fail(reason: str, got: str | None = None) -> TidalDownload:
            note = reason
            if expected and not reason.startswith("ISRC"):
                note += f" (expected ISRC {'/'.join(expected)}, got {got or 'none'})"
            return TidalDownload(
                "no_match",
                f"Verification failed: {note}",
                got_isrc=got,
                expected_isrc="/".join(expected) or None,
                duration_s=length,
                sample_rate=sample_rate,
                bits=bits,
            )

        tags = await asyncio.to_thread(read_tags, path)
        if tags is None:
            return fail("no readable tags")
        got_isrc = (tags.isrc or "").strip().upper() or None
        if not tags.title:
            return fail("missing title tag", got_isrc)
        if clean_title(tags.title) != clean_title(track.title):
            return fail(f"title mismatch (expected {track.title!r}, got {tags.title!r})", got_isrc)
        src_artists = [str(a) for a in (track.artists or []) if a]
        if src_artists:
            file_keys = artist_keys([tags.artist, tags.album_artist])
            if not file_keys & artist_keys(src_artists):
                return fail(
                    f"artist mismatch (expected {src_artists[0]!r}, got {tags.artist!r})",
                    got_isrc,
                )
        if (
            track.duration_ms is not None
            and length > 0
            and abs(length - track.duration_ms / 1000) > VERIFY_DURATION_TOLERANCE_S
        ):
            expected_s = track.duration_ms / 1000
            return fail(
                f"duration mismatch (expected {expected_s:.1f}s, got {length:.1f}s)",
                got_isrc,
            )
        if expected_isrcs:
            if got_isrc is None:
                return fail(f"ISRC missing (expected {expected_isrcs[0]})", None)
            if got_isrc not in expected_isrcs:
                return fail(
                    f"ISRC mismatch (expected {expected_isrcs[0]}, got {got_isrc})", got_isrc
                )

        meta = self._tag_meta(track, match, preferred_isrc=track.isrc or match.track.isrc)
        if not await asyncio.to_thread(write_full_tags, path, meta):
            return fail("could not write tags", got_isrc)
        after = await asyncio.to_thread(read_tags, path)
        final_tag = (after.isrc if after else None) or ""
        if expected_isrcs and final_tag.strip().upper() not in expected_isrcs:
            return fail(
                f"ISRC tag did not stick (expected {expected_isrcs[0]}, got {final_tag or 'none'})",
                final_tag.strip().upper() or None,
            )
        final_isrc: str | None = final_tag.strip().upper() or got_isrc

        if match.track.cover_id:
            await self._embed_cover_best_effort(path, match.track.cover_id)

        size = await asyncio.to_thread(lambda: path.stat().st_size)
        log.info(
            "Tidal track %s verified: ISRC %s (expected %s), %.1fs, %s Hz/%s-bit, %s",
            match.provider_id,
            final_isrc or "none",
            "/".join(expected) or "none",
            length,
            sample_rate,
            bits,
            path.name,
        )
        return TidalDownload(
            "done",
            "",
            path=path,
            bytes_done=size,
            got_isrc=final_isrc,
            expected_isrc="/".join(expected) or None,
            duration_s=length,
            sample_rate=sample_rate,
            bits=bits,
        )

    @staticmethod
    def _tag_meta(track: Track, match: TidalMatch, preferred_isrc: str | None) -> dict[str, str]:
        artists = [str(a) for a in (track.artists or []) if a]
        meta: dict[str, str] = {
            "title": track.title,
            "artist": ", ".join(artists),
            "album": track.album or match.track.album,
        }
        album_artist = (
            track.album_artist or (artists[0] if artists else "") or match.track.album_artist
        )
        if album_artist:
            meta["albumartist"] = album_artist
        if track.track_number is not None:
            meta["tracknumber"] = (
                f"{track.track_number}/{match.track.album_total or track.album_total}"
                if (match.track.album_total or track.album_total)
                else str(track.track_number)
            )
        if track.disc_number is not None:
            meta["discnumber"] = "1/1" if track.disc_number == 1 else str(track.disc_number)
        date = track.album_date or match.track.album_date
        if date:
            meta["date"] = date
        if preferred_isrc:
            meta["isrc"] = preferred_isrc
        return meta

    async def _embed_cover_best_effort(self, path: Path, cover_id: str) -> None:
        try:
            url = COVER_URL.format(cover=cover_id.replace("-", "/"), size=1280)
            resp = await self.http.get(url)
            if resp.status_code != 200 or not resp.content:
                return
            cover_data = resp.content

            def embed() -> None:
                audio = FLAC(path)  # type: ignore[no-untyped-call]
                if audio.pictures:
                    return
                picture = Picture()  # type: ignore[no-untyped-call]
                picture.data = cover_data
                picture.mime = "image/jpeg"
                picture.type = 3
                audio.add_picture(picture)  # type: ignore[no-untyped-call]
                audio.save()

            await asyncio.to_thread(embed)
        except Exception as exc:  # cover is best-effort
            log.info("Could not embed Tidal cover for %s: %s", path.name, exc)


__all__ = [
    "TIDAL_QUALITIES",
    "RejectedCandidate",
    "ResolveOutcome",
    "TidalAlbum",
    "TidalApi",
    "TidalAuth",
    "TidalAuthState",
    "TidalDownload",
    "TidalError",
    "TidalFetcher",
    "TidalMatch",
    "TidalRateLimited",
    "TidalResolver",
    "TidalSession",
    "TidalStatus",
    "TidalTrack",
    "TidalUnauthorized",
    "TidalUnavailable",
    "is_tidal_auth_error",
    "is_tidal_rate_limit",
    "is_tidal_unavailable",
]
