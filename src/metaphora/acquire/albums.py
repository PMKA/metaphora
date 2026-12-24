"""Album fill: which release to fetch, what is already in the library, and the cost.

Kept free of database and HTTP code so the rules (studio album over compilation,
already-in-library skip, size/time estimates) can be tested on their own.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from metaphora.acquire.tidal import TidalAlbum, TidalTrack
from metaphora.core.matching import artist_keys, clean_title
from metaphora.db.tables import Track

ALBUM_MODES = ("song_only", "ask", "whole_album")
DEFAULT_ALBUM_MODE = "ask"
ALBUM_MODE_LABELS = {
    "song_only": "Song only",
    "ask": "Ask each time",
    "whole_album": "Always whole album",
}

# Rough FLAC sizes used for the cost estimate before anything is downloaded.
EST_MB_PER_TRACK = {"high": 24.0, "max": 50.0, "flac": 30.0}
DEFAULT_EST_MB = 24.0

_COMPILATION_RE = re.compile(
    r"\b("
    r"compilation|greatest hits|best of|the best of|collection|anthology|essential|"
    r"ultimate|definitive|singles|very best|number ones|super hits|hits|now that'?s what i call|"
    r"all time greatest|gold"
    r")\b",
    re.IGNORECASE,
)


def is_compilation_title(title: str) -> bool:
    """True when a release title looks like a compilation / best-of rather than a studio album."""
    return bool(_COMPILATION_RE.search(title or ""))


def is_single_release(album: TidalAlbum) -> bool:
    """A release with one or two tracks is a single (or a two-track EP)."""
    return 0 < album.track_total <= 2


def _title_key(text: str) -> str:
    return clean_title(text or "").casefold().strip()


def choose_default_release(
    releases: list[TidalAlbum],
    matched_album_id: str | None,
    song_album_title: str = "",
    *,
    explicit_album_id: str | None = None,
) -> TidalAlbum | None:
    """Pick the release the album fill should default to.

    An explicit choice wins. Otherwise the matched release is kept unless it is a
    compilation or single; in that case the studio album is preferred (and when
    several studio albums exist, the one whose title matches the song's own album).
    """
    if not releases:
        return None
    by_id = {a.id: a for a in releases}
    if explicit_album_id and explicit_album_id in by_id:
        return by_id[explicit_album_id]
    matched = by_id.get(matched_album_id or "")
    if (
        matched is not None
        and not is_compilation_title(matched.title)
        and not is_single_release(matched)
    ):
        return matched
    studio = [a for a in releases if not is_compilation_title(a.title) and not is_single_release(a)]
    if studio:
        want = _title_key(song_album_title)
        if want:
            for album in studio:
                if _title_key(album.title) == want:
                    return album
        return studio[0]
    if matched is not None:
        return matched
    return releases[0]


def estimate_mb(tracks: int, quality: str = "high") -> float:
    per = EST_MB_PER_TRACK.get(quality, DEFAULT_EST_MB)
    return round(max(0, tracks) * per, 1)


def estimate_minutes(tracks: int, hourly_cap: int) -> float | None:
    if hourly_cap <= 0:
        return None
    return round(max(0, tracks) * 60.0 / hourly_cap, 1)


LibraryPresence = Callable[[TidalTrack, str, str], Awaitable[bool]]


def same_recording(song: Track | None, matched: TidalTrack | None, cand: TidalTrack) -> bool:
    """True when ``cand`` is the copy the song's own job will download."""
    if matched is not None and cand.id == matched.id:
        return True
    if song is None:
        return False
    song_isrc = (song.isrc or "").strip().upper()
    cand_isrc = (cand.isrc or "").strip().upper()
    if song_isrc and cand_isrc and song_isrc == cand_isrc:
        if song.duration_ms is not None and cand.duration_s is not None:
            return abs(cand.duration_s - song.duration_ms / 1000.0) <= 5.0
        return True
    # No usable ISRC on one side: fall back to the same title, artist and length
    # (the album copy of the same recording, e.g. studio vs compilation release).
    song_artists = artist_keys([str(a) for a in (song.artists or []) if a])
    cand_names = [*cand.artists, cand.album_artist] if cand.album_artist else list(cand.artists)
    cand_artists = artist_keys(cand_names)
    if not song_artists or not (song_artists & cand_artists):
        return False
    if clean_title(song.title) != clean_title(cand.title):
        return False
    if song.duration_ms is None or cand.duration_s is None:
        return True
    return abs(cand.duration_s - song.duration_ms / 1000.0) <= 5.0


@dataclass(slots=True)
class AlbumTrackStatus:
    track: TidalTrack
    in_library: bool
    missing: bool
    is_song: bool


@dataclass(slots=True)
class ReleaseStatus:
    album: TidalAlbum
    in_library: int
    missing: int
    is_compilation: bool
    is_single: bool
    is_matched: bool
    is_default: bool


@dataclass(slots=True)
class AlbumInfo:
    track_id: str
    decision: str = "match"
    reason: str = ""
    matched: TidalTrack | None = None
    album: TidalAlbum | None = None
    releases: list[ReleaseStatus] = field(default_factory=list)
    tracks: list[AlbumTrackStatus] = field(default_factory=list)
    in_library: int = 0
    missing: int = 0
    missing_excluding_song: int = 0
    est_mb: float = 0.0
    est_minutes: float | None = None
    album_queued: bool = False


async def _presence(tidal_track: TidalTrack, album_title: str, album_artist: str) -> bool:
    return False


async def compute_album_info(
    tidal: Any,
    track: Track,
    *,
    album_id: str | None = None,
    in_library: LibraryPresence | None = None,
    quality: str = "high",
    hourly_cap: int = 100,
    album_queued: bool = False,
) -> AlbumInfo:
    """Resolve the track, list its releases and count what is already in the library."""
    info = AlbumInfo(track_id=track.source_id, album_queued=album_queued)
    outcome = await tidal.resolve(track)
    if outcome.status == "already_in_library":
        info.decision, info.reason = "already_in_library", "Already in the library"
        return info
    if outcome.status != "matched" or outcome.match is None:
        info.decision, info.reason = outcome.status, outcome.reason
        return info
    matched = outcome.match.track
    info.matched = matched
    albums: list[TidalAlbum] = list(await tidal.releases_for(track, matched))
    if album_id and all(a.id != album_id for a in albums):
        extra = await tidal.album(album_id)
        if extra is not None:
            albums.append(extra)
    if not albums and matched.album_id:
        own = await tidal.album(matched.album_id)
        if own is not None:
            albums.append(own)
    selected = choose_default_release(
        albums,
        matched.album_id or None,
        track.album or "",
        explicit_album_id=album_id,
    )
    info.album = selected
    if selected is None:
        info.decision, info.reason = "no_match", "No Tidal release found for this track"
        return info
    check = in_library or _presence
    statuses: list[AlbumTrackStatus] = []
    for cand in selected.tracks:
        present = await check(cand, selected.title, selected.artist)
        statuses.append(
            AlbumTrackStatus(
                track=cand,
                in_library=present,
                missing=not present,
                is_song=same_recording(track, matched, cand),
            )
        )
    info.tracks = statuses
    total = len(statuses)
    in_lib = sum(1 for s in statuses if s.in_library)
    info.in_library, info.missing = in_lib, total - in_lib
    info.missing_excluding_song = sum(1 for s in statuses if s.missing and not s.is_song)
    info.est_mb = estimate_mb(info.missing_excluding_song, quality)
    info.est_minutes = estimate_minutes(info.missing_excluding_song, hourly_cap)
    for rel in albums:
        rel_in_lib = 0
        rel_missing = 0
        if rel.id == selected.id:
            rel_in_lib, rel_missing = info.in_library, info.missing
        info.releases.append(
            ReleaseStatus(
                album=rel,
                in_library=rel_in_lib,
                missing=rel_missing,
                is_compilation=is_compilation_title(rel.title),
                is_single=is_single_release(rel),
                is_matched=rel.id == matched.album_id,
                is_default=rel.id == selected.id,
            )
        )
    return info


@dataclass(slots=True)
class AlbumPlan:
    songs: int = 0
    albums: int = 0
    album_tracks: int = 0
    in_library: int = 0
    missing_songs: int = 0
    est_mb: float = 0.0
    est_minutes: float | None = None
    skipped: int = 0
    selections: list[tuple[Track, TidalAlbum, TidalTrack | None]] = field(default_factory=list)


async def plan_albums(
    tidal: Any,
    tracks: Iterable[Track],
    *,
    in_library: LibraryPresence | None = None,
    quality: str = "high",
    hourly_cap: int = 100,
) -> AlbumPlan:
    """Work out what "Queue songs + albums" would fetch, without queuing anything."""
    plan = AlbumPlan()
    seen_albums: dict[str, TidalAlbum] = {}
    check = in_library or _presence
    excluded_isrcs: set[str] = set()
    for track in tracks:
        plan.songs += 1
        info = await compute_album_info(
            tidal,
            track,
            in_library=check,
            quality=quality,
            hourly_cap=hourly_cap,
        )
        if info.album is None:
            plan.skipped += 1
            continue
        plan.selections.append((track, info.album, info.matched))
        if track.isrc:
            excluded_isrcs.add(track.isrc.strip().upper())
        if info.album.id in seen_albums:
            continue
        seen_albums[info.album.id] = info.album
    for album in seen_albums.values():
        plan.albums += 1
        to_fetch = 0
        in_lib = 0
        for cand in album.tracks:
            present = await check(cand, album.title, album.artist)
            if present:
                in_lib += 1
                continue
            cand_isrc = (cand.isrc or "").strip().upper()
            if cand_isrc and cand_isrc in excluded_isrcs:
                # One of the songs being queued is this recording; it is its own job.
                continue
            to_fetch += 1
        plan.album_tracks += to_fetch
        plan.in_library += in_lib
    plan.est_mb = estimate_mb(plan.songs + plan.album_tracks, quality)
    plan.est_minutes = estimate_minutes(plan.songs + plan.album_tracks, hourly_cap)
    return plan


@dataclass(slots=True)
class AlbumQueueOutcome:
    """What queueing one album did: how many tracks were added and why others were not."""

    album_id: str
    title: str = ""
    artist: str = ""
    year: str | None = None
    track_total: int = 0
    in_library: int = 0
    queued: int = 0
    skipped_existing: int = 0
    skipped_library: int = 0
    skipped_no_flac: int = 0  # picks Tidal only offers in a lossy or Atmos format
    group_id: int | None = None
    existing_group: bool = False
    group_paused: bool = False


@dataclass(slots=True)
class AlbumSelection:
    """One album to queue, with the song that chose it (excluded from children)."""

    album: TidalAlbum
    song: Track | None = None
    matched: TidalTrack | None = None
    # Queue only these Tidal track ids (None: every missing track on the release).
    only: frozenset[str] | None = None


def exclude_for(selection: AlbumSelection) -> tuple[set[str], set[str]]:
    """Tidal ids / ISRCs that the song's own job covers, so album children skip them."""
    ids: set[str] = set()
    isrcs: set[str] = set()
    if selection.matched is not None:
        ids.add(selection.matched.id)
    if selection.song is not None and selection.song.isrc:
        isrcs.add(selection.song.isrc.strip().upper())
    return ids, isrcs
