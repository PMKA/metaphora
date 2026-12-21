"""Plugin contracts and discovery.

A *source* is somewhere playlists come from (Spotify today). A *target* is a music
server that playlists are written to (Navidrome today). Each is found through a
Python entry point, so a new one can ship in this repo or in a separate package:

    [project.entry-points."metaphora.sources"]
    applemusic = "my_pkg:AppleMusicSourceFactory"

A factory is any callable ``(PluginContext) -> Source | Target | None``. Returning
``None`` means "not configured", and the plugin is skipped.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from importlib.metadata import entry_points
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import httpx

from metaphora.core.models import (
    LibraryTrack,
    SourcePlaylist,
    SourcePlaylistSummary,
    SourceTrack,
    TargetPlaylist,
)

if TYPE_CHECKING:
    from metaphora.config import Settings

log = logging.getLogger(__name__)


class KeyValueStore(Protocol):
    """Small persistent store a plugin can keep tokens and cursors in."""

    async def get(self, key: str) -> str | None: ...
    async def set(self, key: str, value: str | None) -> None: ...


@dataclass(frozen=True, slots=True)
class PluginStatus:
    ready: bool
    detail: str = ""
    account: str | None = None


@runtime_checkable
class Source(Protocol):
    name: str

    async def status(self) -> PluginStatus: ...
    async def list_playlists(self) -> list[SourcePlaylistSummary]: ...
    async def get_playlist(self, summary: SourcePlaylistSummary) -> SourcePlaylist: ...
    async def fetch_cover(self, summary: SourcePlaylistSummary) -> tuple[bytes, str] | None:
        """Return (image bytes, content type) for the playlist cover, if it has one."""
        ...


@runtime_checkable
class Target(Protocol):
    name: str
    supports_cover_upload: bool

    async def status(self) -> PluginStatus: ...
    def library(self) -> AsyncIterator[LibraryTrack]:
        """Yield every track in the library. Used to build the match index."""
        ...

    async def search(self, track: SourceTrack, limit: int = 20) -> list[LibraryTrack]:
        """Targeted lookup, used when the full library cannot be listed."""
        ...

    async def get_playlist(self, target_id: str) -> TargetPlaylist | None: ...
    async def find_own_playlist(self, name: str, marker: str) -> TargetPlaylist | None:
        """Find a playlist this tool made earlier (its comment contains ``marker``).
        Lets a fresh database adopt existing playlists instead of duplicating them."""
        ...

    async def create_playlist(self, name: str, track_ids: list[str]) -> str: ...
    async def replace_tracks(self, target_id: str, track_ids: list[str]) -> None: ...
    async def update_details(self, target_id: str, *, name: str, comment: str) -> None: ...
    async def set_cover(self, target_id: str, image: bytes, content_type: str) -> None: ...
    async def start_scan(self) -> None: ...
    async def scanning(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class PluginContext:
    settings: Settings
    http: httpx.AsyncClient
    kv: KeyValueStore


PluginFactory = Callable[[PluginContext], object | None]


def _load(group: str, ctx: PluginContext, wanted: str) -> object | None:
    found = {ep.name: ep for ep in entry_points(group=group)}
    ep = found.get(wanted)
    if ep is None:
        log.error(
            "No %s plugin named %r (installed: %s)", group, wanted, ", ".join(found) or "none"
        )
        return None
    factory: PluginFactory = ep.load()
    return factory(ctx)


def load_source(ctx: PluginContext) -> Source | None:
    plugin = _load("metaphora.sources", ctx, ctx.settings.source)
    return plugin if isinstance(plugin, Source) else None


def load_target(ctx: PluginContext) -> Target | None:
    plugin = _load("metaphora.targets", ctx, ctx.settings.target)
    return plugin if isinstance(plugin, Target) else None
