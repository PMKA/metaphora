"""Plain data types shared by every source, target and the sync engine.

Sources and targets only ever exchange these types, never their own API payloads,
so a new plugin only has to translate its service into these shapes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


@dataclass(frozen=True, slots=True)
class SourceTrack:
    """A track as a streaming source describes it."""

    source_id: str
    title: str
    artists: tuple[str, ...]
    album: str = ""
    duration_ms: int | None = None
    isrc: str | None = None
    track_number: int | None = None
    disc_number: int | None = None
    url: str | None = None
    album_artist: str = ""
    album_date: str | None = None
    album_total: int | None = None

    @property
    def primary_artist(self) -> str:
        return self.artists[0] if self.artists else ""

    @property
    def display(self) -> str:
        return f"{', '.join(self.artists)} - {self.title}"


@dataclass(frozen=True, slots=True)
class SourcePlaylistSummary:
    """Playlist metadata, cheap to list."""

    source_id: str
    name: str
    description: str = ""
    owner: str = ""
    owned_by_user: bool = True
    track_count: int = 0
    snapshot: str | None = None
    image_url: str | None = None
    url: str | None = None


@dataclass(slots=True)
class SourcePlaylist:
    """A playlist with its ordered items. Unsupported items (podcast episodes,
    local files) are counted in ``skipped`` so the UI can say why a count differs."""

    summary: SourcePlaylistSummary
    tracks: list[SourceTrack] = field(default_factory=list)
    skipped: int = 0


@dataclass(frozen=True, slots=True)
class LibraryTrack:
    """A track that already exists in the target library."""

    target_id: str
    title: str
    artist: str
    artists: tuple[str, ...] = ()
    album: str = ""
    album_artist: str = ""
    duration_s: int | None = None
    isrcs: tuple[str, ...] = ()
    path: str | None = None

    @property
    def all_artists(self) -> tuple[str, ...]:
        names = [*self.artists, self.artist, self.album_artist]
        seen: dict[str, None] = {}
        for n in names:
            if n:
                seen.setdefault(n, None)
        return tuple(seen)


@dataclass(frozen=True, slots=True)
class TargetPlaylist:
    target_id: str
    name: str
    track_ids: tuple[str, ...] = ()


class MatchMethod(StrEnum):
    OVERRIDE = "override"
    ISRC = "isrc"
    EXACT = "exact"
    FUZZY = "fuzzy"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class Candidate:
    track: LibraryTrack
    score: float
    reason: str = ""  # why the matcher refused this candidate ("" when it was acceptable)


@dataclass(frozen=True, slots=True)
class MatchResult:
    source: SourceTrack
    method: MatchMethod
    track: LibraryTrack | None = None
    score: float = 0.0
    candidates: tuple[Candidate, ...] = ()
    reason: str = ""

    @property
    def matched(self) -> bool:
        return self.track is not None
