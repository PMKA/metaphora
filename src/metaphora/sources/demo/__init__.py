"""A built-in demo source with made-up playlists.

Set METAPHORA_SOURCE=demo to try Metaphora, develop the UI, or test against a
real Navidrome without a Spotify account. scripts/dev_library.py builds a sample
library that partly matches these playlists.
"""

from __future__ import annotations

import struct
import zlib
from typing import Any, cast

from metaphora.core.models import SourcePlaylist, SourcePlaylistSummary, SourceTrack
from metaphora.core.plugins import PluginContext, PluginStatus
from metaphora.sources.demo.data import PLAYLISTS, TrackSpec


def cover_png(rgb: tuple[int, int, int], size: int = 300) -> bytes:
    """A plain square cover: base colour with a darker lower band."""
    r, g, b = rgb
    rows = []
    for y in range(size):
        k = 0.55 if y > size * 0.62 else 1.0
        px = bytes((int(r * k), int(g * k), int(b * k)))
        rows.append(b"\x00" + px * size)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
        + chunk(b"IEND", b"")
    )


class DemoSource:
    name = "demo"

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url

    async def status(self) -> PluginStatus:
        return PluginStatus(True, "Demo data", "demo")

    def _summary(self, p: dict[str, Any]) -> SourcePlaylistSummary:
        tracks = cast(list[TrackSpec], p["tracks"])
        return SourcePlaylistSummary(
            source_id=str(p["id"]),
            name=str(p["name"]),
            description=str(p["description"]),
            owner=str(p.get("owner", "you")),
            owned_by_user="owner" not in p,
            track_count=len(tracks),
            snapshot="1",
            image_url=f"{self.base_url}/api/demo/cover/{p['id']}.png",
        )

    async def list_playlists(self) -> list[SourcePlaylistSummary]:
        return [self._summary(p) for p in PLAYLISTS]

    async def get_playlist(self, summary: SourcePlaylistSummary) -> SourcePlaylist:
        p = next(p for p in PLAYLISTS if p["id"] == summary.source_id)
        tracks = [
            SourceTrack(
                f"{p['id']}:{i}",
                title,
                tuple(a.strip() for a in artist.split(" feat. ")),
                album,
                secs * 1000,
                isrc,
            )
            for i, (title, artist, album, secs, isrc, _) in enumerate(
                cast(list[TrackSpec], p["tracks"])
            )
        ]
        return SourcePlaylist(summary, tracks)

    async def fetch_cover(self, summary: SourcePlaylistSummary) -> tuple[bytes, str] | None:
        p = next(p for p in PLAYLISTS if p["id"] == summary.source_id)
        return cover_png(cast(tuple[int, int, int], p["color"])), "image/png"


def DemoSourceFactory(ctx: PluginContext) -> DemoSource:
    return DemoSource(ctx.settings.base_url)
