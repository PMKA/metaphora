"""Shared fakes for the Tidal tests (no network, fake tiddl binary)."""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from pathlib import Path
from typing import Any

from metaphora.acquire.tags import write_full_tags
from metaphora.acquire.tidal import TidalAlbum, TidalCatalog, TidalTrack
from metaphora.config import Settings
from metaphora.db.engine import Database
from metaphora.db.tables import Download, Track

FIXTURE_FLAC = Path(__file__).parent / "fixtures" / "silence.flac"


def ttl(seconds: int = 3600) -> int:
    return int(time.time()) + seconds


def write_auth(
    tiddl_dir: Path,
    *,
    token: str = "TOKEN-1",
    expires_at: int | None = None,
    user_id: str = "12345",
    country: str = "NZ",
    refresh_token: str = "REFRESH-1",
) -> Path:
    tiddl_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "token": token,
        "refresh_token": refresh_token,
        "expires_at": ttl(3600) if expires_at is None else expires_at,
        "user_id": user_id,
        "country_code": country,
    }
    path = tiddl_dir / "auth.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def write_script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


def make_tagged_flac(
    path: Path,
    *,
    title: str = "Fake Song",
    artist: str = "Fake Artist",
    album: str = "Album",
    isrc: str | None = "TIDALISRC",
    tracknumber: str | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE_FLAC, path)
    meta = {"title": title, "artist": artist, "album": album}
    if isrc:
        meta["isrc"] = isrc
    if tracknumber:
        meta["tracknumber"] = tracknumber
    assert write_full_tags(path, meta)
    return path


def make_track(source_id: str = "t1", **overrides: Any) -> Track:
    defaults: dict[str, Any] = {
        "source_id": source_id,
        "url": f"https://open.spotify.com/track/{source_id}",
        "title": "Fake Song",
        "artists": ["Fake Artist"],
        "album": "Album",
        "isrc": "SPOTIFYISRC",
        "duration_ms": 100,
    }
    defaults.update(overrides)
    return Track(**defaults)


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "data_dir": tmp_path,
        "inbox_dir": tmp_path / "inbox",
        "library_dir": tmp_path / "library",
        "download_gap_seconds": 0,
        "tidal_gap_seconds": 0,
        "tiddl_path": tmp_path / "tiddl",
    }
    base.update(overrides)
    return Settings(**base)


class FakeApi:
    """Stand-in for TidalApi returning canned Tidal tracks by ISRC/query."""

    def __init__(
        self,
        *,
        by_isrc: dict[str, list[TidalTrack]] | None = None,
        search: dict[str, list[TidalTrack]] | None = None,
        default_search: list[TidalTrack] | None = None,
        albums: dict[str, TidalAlbum] | None = None,
        subscription: dict[str, Any] | None = None,
        subscription_error: Exception | None = None,
    ) -> None:
        self.isrc_map = by_isrc or {}
        self.search_map = search or {}
        self.default_search = default_search or []
        self.albums = albums or {}
        self.subscription_data = subscription or {}
        self.subscription_error = subscription_error
        self.calls: list[str] = []

    async def by_isrc(self, isrc: str) -> list[TidalTrack]:
        self.calls.append(f"isrc:{isrc}")
        return list(self.isrc_map.get(isrc.upper(), []))

    async def search(self, query: str, limit: int = 15) -> list[TidalTrack]:
        self.calls.append(f"search:{query}")
        for key, tracks in self.search_map.items():
            if key.casefold() in query.casefold():
                return list(tracks)[:limit]
        return list(self.default_search)[:limit]

    async def search_catalog(self, query: str, *, limit: int = 25, offset: int = 0) -> TidalCatalog:
        self.calls.append(f"catalog:{query}:{offset}")
        tracks, albums = self.default_search, list(self.albums.values())
        return TidalCatalog(tuple(tracks), tuple(albums), len(tracks), len(albums))

    async def track(self, track_id: str) -> TidalTrack | None:
        self.calls.append(f"track:{track_id}")
        pool = list(self.default_search)
        for items in self.isrc_map.values():
            pool.extend(items)
        for items in self.search_map.values():
            pool.extend(items)
        for t in pool:
            if t.id == track_id:
                return t
        return None

    async def album(self, album_id: str) -> TidalAlbum | None:
        self.calls.append(f"album:{album_id}")
        return self.albums.get(album_id)

    async def ping(self) -> None:
        self.calls.append("ping")

    async def ensure_fresh(self, within: float = 900.0) -> bool:
        self.calls.append("ensure_fresh")
        return True

    async def subscription(self) -> dict[str, Any]:
        self.calls.append("subscription")
        if self.subscription_error is not None:
            raise self.subscription_error
        return dict(self.subscription_data)


def tidal_track(
    tid: str = "49841214",
    *,
    title: str = "Fake Song",
    artists: tuple[str, ...] = ("Fake Artist",),
    album: str = "Album",
    album_id: str = "",
    duration_s: int | None = 200,
    isrc: str | None = "TIDALISRC",
    cover_id: str | None = None,
    audio_modes: tuple[str, ...] = (),
    audio_quality: str = "",
    stream_ready: bool | None = None,
    allow_streaming: bool | None = None,
    track_number: int | None = None,
    disc_number: int | None = None,
    album_date: str | None = None,
    album_total: int | None = None,
) -> TidalTrack:
    return TidalTrack(
        id=tid,
        title=title,
        artists=artists,
        album=album,
        album_artist=artists[0] if artists else "",
        duration_s=duration_s,
        isrc=isrc,
        cover_id=cover_id,
        audio_modes=audio_modes,
        audio_quality=audio_quality,
        stream_ready=stream_ready,
        allow_streaming=allow_streaming,
        track_number=track_number,
        disc_number=disc_number,
        album_date=album_date,
        album_total=album_total,
        album_id=album_id,
    )


def tidal_album(
    album_id: str,
    title: str = "Album",
    artist: str = "Fake Artist",
    *,
    year: str | None = "2020",
    tracks: list[TidalTrack] | None = None,
    track_total: int | None = None,
    disc_total: int = 1,
) -> TidalAlbum:
    items = list(tracks or [])
    return TidalAlbum(
        id=album_id,
        title=title,
        artist=artist,
        album_artist=artist,
        year=year,
        track_total=track_total if track_total is not None else len(items),
        tracks=tuple(items),
        disc_total=disc_total,
    )


async def wait_for(
    db: Database,
    source_id: str,
    status: str,
    *,
    source: str = "tidal",
    timeout: float = 15.0,  # noqa: ASYNC109
) -> Download:

    async def poll() -> Download:
        async with db.session() as s:
            row = await s.get(Download, (source_id, source))
            if row is None or row.status != status:
                raise RuntimeError(f"status {row.status if row else 'missing'}")
            return row

    for _ in range(int(timeout * 10)):
        try:
            return await poll()
        except RuntimeError:
            await asyncio.sleep(0.1)
    raise AssertionError(f"{source} job {source_id} never reached {status}")


async def wait_until(predicate: Any, timeout: float = 15.0) -> None:  # noqa: ASYNC109
    for _ in range(int(timeout * 10)):
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        await asyncio.sleep(0.1)
    raise AssertionError("condition never became true")
