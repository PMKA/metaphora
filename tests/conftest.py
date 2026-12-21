from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from metaphora.core.models import (
    LibraryTrack,
    SourcePlaylist,
    SourcePlaylistSummary,
    SourceTrack,
    TargetPlaylist,
)
from metaphora.core.plugins import PluginStatus
from metaphora.db.engine import Database, migrate


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[Database]:
    path = tmp_path / "test.db"
    migrate(path)
    database = Database(path)
    yield database
    await database.close()


class FakeSource:
    name = "spotify"

    def __init__(self) -> None:
        self.playlists: dict[str, SourcePlaylist] = {}

    def add(self, pid: str, name: str, tracks: list[SourceTrack], image: str | None = None) -> None:
        self.playlists[pid] = SourcePlaylist(
            SourcePlaylistSummary(
                pid, name, "<b>desc</b>", "me", True, len(tracks), "snap1", image
            ),
            tracks,
        )

    async def status(self) -> PluginStatus:
        return PluginStatus(True)

    async def list_playlists(self) -> list[SourcePlaylistSummary]:
        return [p.summary for p in self.playlists.values()]

    async def get_playlist(self, summary: SourcePlaylistSummary) -> SourcePlaylist:
        return self.playlists[summary.source_id]

    async def fetch_cover(self, summary: SourcePlaylistSummary) -> tuple[bytes, str] | None:
        return (b"img:" + (summary.image_url or "").encode(), "image/jpeg")


class FakeTarget:
    name = "navidrome"
    supports_cover_upload = True

    def __init__(self, tracks: list[LibraryTrack]) -> None:
        self.tracks = tracks
        self.playlists: dict[str, TargetPlaylist] = {}
        self.comments: dict[str, str] = {}
        self.covers: dict[str, bytes] = {}
        self.calls: list[str] = []
        self._n = 0

    async def status(self) -> PluginStatus:
        return PluginStatus(True)

    async def library(self) -> AsyncIterator[LibraryTrack]:
        for t in self.tracks:
            yield t

    async def search(self, track: SourceTrack, limit: int = 20) -> list[LibraryTrack]:
        return []

    async def get_playlist(self, target_id: str) -> TargetPlaylist | None:
        return self.playlists.get(target_id)

    async def find_own_playlist(self, name: str, marker: str) -> TargetPlaylist | None:
        for tid, p in self.playlists.items():
            if p.name == name and marker in self.comments.get(tid, ""):
                return p
        return None

    async def create_playlist(self, name: str, track_ids: list[str]) -> str:
        self._n += 1
        tid = f"nd{self._n}"
        self.playlists[tid] = TargetPlaylist(tid, name, tuple(track_ids))
        self.calls.append("create")
        return tid

    async def replace_tracks(self, target_id: str, track_ids: list[str]) -> None:
        p = self.playlists[target_id]
        self.playlists[target_id] = TargetPlaylist(target_id, p.name, tuple(track_ids))
        self.calls.append("replace")

    async def update_details(self, target_id: str, *, name: str, comment: str) -> None:
        p = self.playlists[target_id]
        self.playlists[target_id] = TargetPlaylist(target_id, name, p.track_ids)
        self.comments[target_id] = comment
        self.calls.append("details")

    async def set_cover(self, target_id: str, image: bytes, content_type: str) -> None:
        self.covers[target_id] = image
        self.calls.append("cover")

    async def start_scan(self) -> None:
        self.calls.append("scan")

    async def scanning(self) -> bool:
        return False
