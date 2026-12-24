"""Provider-aware downloads: Tidal (tiddl) first, Spotify (spotify-lossless) fallback.

Jobs live in the ``downloads`` table keyed by ``(source_id, source)``. Files land
in the import inbox, so the existing importer tags and files them and the next
sync slots them into playlists. Provider order and enable flags are configurable;
each provider has its own pause keys, and Tidal runs a configurable number of
concurrent downloads within the worker pool, with a minimum gap between starts
and an hourly soft cap that is shared by every Tidal worker.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError

from metaphora.acquire.albums import (
    ALBUM_MODES,
    DEFAULT_ALBUM_MODE,
    AlbumQueueOutcome,
    AlbumSelection,
    choose_default_release,
    same_recording,
)
from metaphora.acquire.enqueue_jobs import EnqueueJobs
from metaphora.acquire.resolve_store import record_from_outcome, upsert_record
from metaphora.acquire.sources import (
    PROVIDERS,
    SOURCE_LABELS,
    declared_qualities,
    spec_for,
)
from metaphora.acquire.tidal import (
    TIDAL_QUALITIES,
    TidalAlbum,
    TidalError,
    TidalFetcher,
    TidalMatch,
    TidalRateLimited,
    TidalTrack,
    TidalUnauthorized,
)
from metaphora.config import Settings
from metaphora.db.engine import Database
from metaphora.db.tables import AlbumGroup, Download, Track, utcnow

log = logging.getLogger(__name__)

QUALITIES = ("best", "flac", "ogg320", "ogg160", "aac")
BIN_NAME = "spotify-lossless"
SOURCE_MODES = ("fallback", "single")
# Enqueue works in chunks: one prefetch + one short write transaction per chunk, so
# queueing a whole Missing list (~5,000 tracks) never holds the SQLite write lock
# for more than a moment and a concurrent sync keeps working.
ENQUEUE_CHUNK = 500
# Per-track library checks are HTTP calls; a bounded pool keeps a bulk enqueue fast.
LIBRARY_CHECK_CONCURRENCY = 32
# Navidrome answers roughly 50 searches a second however many run at once, so a big
# enqueue cannot be made fast by raising the concurrency. Above this many tracks the
# enqueue skips the per-track library check; the download worker repeats the check
# right before it fetches a track, so a track already in the library is still skipped.
LIBRARY_CHECK_INLINE_MAX = 200
IN_LIBRARY_NOTE = "Already in the library"
# A chunk's short write transaction can lose a race with another writer (a worker, a
# second request); retry it from a fresh snapshot.
ENQUEUE_RETRIES = 3
ENQUEUE_RETRY_DELAY = 0.05

_BITRATE_RE = re.compile(r"(\d+)\s*bit/s", re.IGNORECASE)


def _parse_bitrate(line: str) -> int | None:
    match = _BITRATE_RE.search(line)
    return int(match.group(1)) if match else None


def is_rate_limit_error(detail: str) -> bool:
    """The binary's message when Spotify throttles the account's streaming requests."""
    text = detail.lower()
    return "rate limiting this account" in text or ("rate limit" in text and "spotify" in text)


def is_no_flac_error(quality: str, detail: str) -> bool:
    """Recognise spotify-lossless saying the track has no FLAC version."""
    if quality != "flac":
        return False
    text = detail.lower()
    return (
        "does not offer the requested format" in text
        or ("requested format" in text and "flac" in text)
        or "not available in flac" in text
    )


def default_bin_path(module_file: Path | None = None, prefix: Path | None = None) -> Path:
    """Find the bundled binary in both editable checkouts and non-editable installs."""
    module_file = Path(__file__).resolve() if module_file is None else module_file
    prefix = Path(sys.prefix) if prefix is None else prefix
    packaged = prefix.parent / "bin" / BIN_NAME  # e.g. /app/bin in the image
    checkout = (
        module_file.parents[3] / "bin" / BIN_NAME if len(module_file.parents) > 3 else packaged
    )
    if packaged.is_file():
        return packaged
    if checkout.is_file():
        return checkout
    parts = module_file.parts
    if "site-packages" in parts or "dist-packages" in parts:
        return packaged
    return checkout


DEFAULT_BIN = default_bin_path()

REFUSED_STATUSES = frozenset(
    {
        "no_flac",
        "not_found",
        "not_streamable",
        "no_match",
        "rate_limited",
        "blocked",
        "needs_review",
        "cancelled",
    }
)
# Album child jobs that are never queued again: waiting, working or finished.
SETTLED_STATUSES = ("queued", "running", "done", "skipped")
PAUSE_MANUAL = "manual"
PAUSE_RATE_LIMIT = "rate_limit"
PAUSE_LEGACY = "legacy"
CANCELLED_BY_USER = "cancelled by you"
ACTIVE_STATUSES = frozenset({"queued", "running", "done"})


def _rows_by_track(rows: list[Download]) -> dict[str, list[Download]]:
    """Group download rows by track, newest first (the order a retry picks from)."""
    grouped: dict[str, list[Download]] = {}
    for row in rows:
        grouped.setdefault(row.source_id, []).append(row)
    for track_rows in grouped.values():
        # Newest first; a NULL updated_at (legacy row) sorts last, as ORDER BY ... DESC did.
        track_rows.sort(key=lambda r: (r.updated_at is not None, r.updated_at), reverse=True)
    return grouped


def _has_active_row(rows: list[Download]) -> bool:
    return any(r.status in ACTIVE_STATUSES for r in rows)


@dataclass(frozen=True)
class PauseState:
    """Why a source is paused and until when."""

    until: datetime
    reason: str  # manual | rate_limit | legacy


LibraryCheck = Callable[[Track], Awaitable[bool]]


def track_from_album_track(
    tidal_track: TidalTrack, album: TidalAlbum, *, source_id: str | None = None
) -> Track:
    """An in-memory Track for an album track that has no row in ``tracks``."""
    artists = list(tidal_track.artists)
    if not artists and album.artist:
        artists = [album.artist]
    total = tidal_track.album_total or (len(album.tracks) if album.tracks else None)
    return Track(
        source_id=source_id or f"tidal:{tidal_track.id}",
        title=tidal_track.title,
        artists=artists,
        album=tidal_track.album or album.title,
        album_artist=tidal_track.album_artist or album.artist or (artists[0] if artists else None),
        album_date=tidal_track.album_date or album.year,
        album_total=total,
        track_number=tidal_track.track_number,
        disc_number=tidal_track.disc_number,
        duration_ms=tidal_track.duration_s * 1000 if tidal_track.duration_s is not None else None,
        isrc=tidal_track.isrc,
        url=f"https://tidal.com/track/{tidal_track.id}",
    )


def track_from_download(row: Download) -> Track:
    """Rebuild the verification tags for an album child job from its own row."""
    return Track(
        source_id=row.source_id,
        title=row.title,
        artists=list(row.artists or []),
        album=row.album or "",
        album_artist=row.album_artist,
        album_date=row.album_date,
        album_total=row.album_total,
        track_number=row.track_number,
        disc_number=row.disc_number,
        duration_ms=row.duration_ms,
        isrc=row.isrc,
        url=row.url,
    )


class Downloader:
    MAX_WORKERS = 3
    DEFAULT_PAUSE = 15 * 60
    MAX_PAUSE = 6 * 3600

    def __init__(
        self,
        db: Database,
        settings: Settings,
        *,
        tidal: TidalFetcher | None = None,
        library_has: LibraryCheck | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.tidal = tidal
        self.library_has = library_has
        self.enqueue_jobs = EnqueueJobs()
        self._tasks: list[asyncio.Task[None]] = []
        self._waking = asyncio.Event()
        self._stop = asyncio.Event()
        self._claim_lock = asyncio.Lock()
        self._pause_lock = asyncio.Lock()
        self._match_lock = asyncio.Lock()
        self._claimed_files: set[str] = set()
        self._tidal_inflight = 0
        self._last_tidal_started: datetime | None = None

    # -- availability ---------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self.settings.download_enabled and self.settings.inbox_dir is not None

    @property
    def bin_path(self) -> Path:
        return self.settings.download_bin or DEFAULT_BIN

    @property
    def credentials(self) -> Path:
        return self.settings.download_credentials or (
            self.settings.data_dir / "spotify-credentials.json"
        )

    def healthy(self) -> bool:
        return self.enabled and self.bin_path.exists()

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        if self.settings.download_proxy:
            env["HTTPS_PROXY"] = self.settings.download_proxy
            env["ALL_PROXY"] = self.settings.download_proxy
            env["https_proxy"] = self.settings.download_proxy
            env["all_proxy"] = self.settings.download_proxy
        return env

    # -- provider settings ------------------------------------------------------

    @staticmethod
    def _enabled_key(source: str) -> str:
        return f"{source}_enabled"

    @staticmethod
    def _quality_key(source: str) -> str:
        if source == "tidal":
            return "tidal_quality"
        if source == "spotify":
            return "spotify_quality"
        return f"{source}_quality"

    async def source_mode(self) -> str:
        from metaphora.db.engine import DbKeyValueStore

        stored = await DbKeyValueStore(self.db, prefix="dl:").get("mode")
        if stored in SOURCE_MODES:
            return stored
        return self.settings.download_source_mode

    async def set_source_mode(self, mode: str) -> None:
        from metaphora.db.engine import DbKeyValueStore

        if mode not in SOURCE_MODES:
            raise ValueError("Source mode must be 'fallback' or 'single'")
        await DbKeyValueStore(self.db, prefix="dl:").set("mode", mode)

    async def source_order(self) -> list[str]:
        """Every known source in priority order (DB overrides env)."""
        from metaphora.db.engine import DbKeyValueStore

        store = DbKeyValueStore(self.db, prefix="dl:")
        stored = await store.get("sources")
        raw = stored.split(",") if stored is not None else self.settings.download_source_order
        order: list[str] = []
        for item in raw:
            name = item.strip().lower()
            if name in PROVIDERS and name not in order:
                order.append(name)
        if not order:
            for name in self.settings.download_source_order or list(PROVIDERS):
                if name in PROVIDERS and name not in order:
                    order.append(name)
        for name in PROVIDERS:
            if name not in order:
                order.append(name)
        return order

    async def set_source_order(self, sources: list[str]) -> None:
        from metaphora.db.engine import DbKeyValueStore

        clean: list[str] = []
        for item in sources:
            name = item.strip().lower()
            if name in PROVIDERS and name not in clean:
                clean.append(name)
            elif name and name not in PROVIDERS:
                raise ValueError(f"Unknown download source: {item}")
        if not clean:
            raise ValueError("Pick at least one download source")
        for name in PROVIDERS:
            if name not in clean:
                clean.append(name)
        await DbKeyValueStore(self.db, prefix="dl:").set("sources", ",".join(clean))

    async def source_enabled(self, source: str) -> bool:
        from metaphora.db.engine import DbKeyValueStore

        source = source.strip().lower()
        if source not in PROVIDERS:
            return False
        stored = await DbKeyValueStore(self.db, prefix="dl:").get(self._enabled_key(source))
        if stored is not None:
            return stored == "1"
        defaults = {
            "tidal": self.settings.tidal_enabled,
            "spotify": self.settings.spotify_download_enabled,
        }
        return defaults.get(source, False)

    async def set_source_enabled(self, source: str, on: bool) -> None:
        from metaphora.db.engine import DbKeyValueStore

        source = source.strip().lower()
        if source not in PROVIDERS:
            raise ValueError("Unknown download source")
        await DbKeyValueStore(self.db, prefix="dl:").set(
            self._enabled_key(source), "1" if on else "0"
        )

    async def tidal_enabled(self) -> bool:
        return await self.source_enabled("tidal")

    async def set_tidal_enabled(self, on: bool) -> None:
        await self.set_source_enabled("tidal", on)

    async def spotify_enabled(self) -> bool:
        return await self.source_enabled("spotify")

    async def set_spotify_enabled(self, on: bool) -> None:
        await self.set_source_enabled("spotify", on)

    async def source_quality(self, source: str) -> str:
        from metaphora.db.engine import DbKeyValueStore

        source = source.strip().lower()
        spec = spec_for(source)
        if spec is None:
            return ""
        stored = await DbKeyValueStore(self.db, prefix="dl:").get(self._quality_key(source))
        if source == "tidal":
            return stored if stored in TIDAL_QUALITIES else self.settings.tidal_quality
        if source == "spotify":
            if stored is None:
                # Legacy single-provider key from before per-source settings.
                stored = await DbKeyValueStore(self.db, prefix="dl:").get("quality")
            return stored if stored in QUALITIES else self.settings.download_quality
        return stored or spec.default_quality

    async def set_source_quality(self, source: str, quality: str) -> None:
        from metaphora.db.engine import DbKeyValueStore

        source = source.strip().lower()
        if source not in PROVIDERS:
            raise ValueError("Unknown download source")
        allowed: tuple[str, ...] = TIDAL_QUALITIES if source == "tidal" else QUALITIES
        if source == "spotify":
            allowed = QUALITIES
        elif source != "tidal":
            allowed = tuple(option.id for option in declared_qualities(source))
        if quality not in allowed:
            raise ValueError(f"Unsupported {source} quality: {quality}")
        await DbKeyValueStore(self.db, prefix="dl:").set(self._quality_key(source), quality)

    async def tidal_quality(self) -> str:
        return await self.source_quality("tidal")

    async def set_tidal_quality(self, quality: str) -> None:
        if quality not in TIDAL_QUALITIES:
            raise ValueError("Tidal quality must be high or max")
        await self.set_source_quality("tidal", quality)

    async def _job_quality(self, source: str, explicit: str | None = None) -> str:
        if explicit:
            if source == "tidal" and explicit in TIDAL_QUALITIES:
                return explicit
            if source == "spotify" and explicit in QUALITIES:
                return explicit
            if source not in ("tidal", "spotify") and explicit in {
                option.id for option in declared_qualities(source)
            }:
                return explicit
        return await self.source_quality(source)

    async def enabled_sources(self) -> list[str]:
        return [s for s in await self.source_order() if await self.source_enabled(s)]

    async def single_source(self) -> str | None:
        """The one source allowed in single-source mode (first enabled in order)."""
        enabled = await self.enabled_sources()
        return enabled[0] if enabled else None

    async def _source_usable(self, source: str) -> bool:
        if source == "tidal":
            return (
                self.tidal is not None
                and self.tidal.configured()
                and await self.paused_until("tidal") is None
            )
        if source == "spotify":
            return await self.paused_until("spotify") is None
        return False

    async def eligible_sources(self) -> list[str]:
        """Providers that may be used right now, in configured order."""
        mode = await self.source_mode()
        order = await self.enabled_sources()
        if mode == "single":
            order = order[:1]
        out: list[str] = []
        for source in order:
            if await self._source_usable(source):
                out.append(source)
        return out

    async def _single_mode_note(self, source: str) -> str:
        if await self.source_mode() != "single":
            return ""
        others = [SOURCE_LABELS.get(s, s) for s in PROVIDERS if s != source]
        label = SOURCE_LABELS.get(source, source)
        if not others:
            return f" (single-source mode: only {label} allowed)"
        return f" (single-source mode: only {label} allowed; {', '.join(others)} not tried)"

    async def _record_attempt_in_session(
        self,
        session: Any,
        track_id: str,
        source: str,
        status: str,
        reason: str = "",
    ) -> None:
        """Append this source's outcome to the track's attempt chain on every row."""
        rows = (await session.scalars(select(Download).where(Download.source_id == track_id))).all()
        if not rows:
            return
        base: list[dict[str, Any]] = []
        for row in rows:
            existing = row.attempts if isinstance(row.attempts, list) else []
            if len(existing) > len(base):
                base = [dict(entry) for entry in existing if isinstance(entry, dict)]
        entry: dict[str, Any] = {
            "source": source,
            "status": "ok" if status == "done" else status,
            "reason": (reason or "")[:300],
        }
        if (
            base
            and base[-1].get("source") == entry["source"]
            and base[-1].get("status") == entry["status"]
            and base[-1].get("reason") == entry["reason"]
        ):
            chain = base
        else:
            chain = [*base, entry]
        for row in rows:
            row.attempts = [dict(item) for item in chain]

    # -- lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        if not self.enabled:
            return
        self._stop.clear()
        self._tidal_inflight = 0
        self._last_tidal_started = None
        # Jobs left "running" by a restart never finished; put them back in the queue.
        async with self.db.session() as s:
            stuck = (await s.scalars(select(Download).where(Download.status == "running"))).all()
            for row in stuck:
                row.status, row.error, row.updated_at = "queued", "Interrupted by restart", utcnow()
                row.started_at = None
                row.bytes_done = row.bytes_total_est = row.bitrate = None
        self._tasks = [
            asyncio.create_task(self._worker(i), name=f"downloads-{i}")
            for i in range(self.MAX_WORKERS)
        ]

    async def stop(self) -> None:
        await self.enqueue_jobs.stop()
        self._stop.set()
        self._waking.set()
        for task in self._tasks:
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    def wake(self) -> None:
        self._waking.set()

    # -- queue ----------------------------------------------------------------

    async def enqueue(
        self,
        track_ids: list[str],
        quality: str | None = None,
        *,
        limit: int | None = None,
        retry: bool = False,
        retry_source: str | None = None,
        pinned_source: str | None = None,
        auto: bool = False,
        added_out: list[str] | None = None,
        check_library: bool = True,
        progress: Callable[[int, int], None] | None = None,
    ) -> int:
        """Queue tracks for download. Returns how many tracks were newly queued.

        ``check_library=False`` skips the per-track library lookup at enqueue time (the
        worker repeats it before downloading). ``progress(processed, added)`` is called
        after every chunk.

        ``pinned_source`` is a one-off per-row source choice: only that source is
        used for the job and fallback to another source is disabled. ``auto`` marks
        jobs queued by the automatic sync fetcher; ``added_out`` collects their ids.
        """
        qualities = QUALITIES + TIDAL_QUALITIES
        explicit = quality if quality in qualities else None
        eligible = await self.eligible_sources()
        pinned: str | None = None
        if pinned_source:
            pinned = pinned_source.strip().lower()
            if pinned not in PROVIDERS:
                raise ValueError("Unknown download source")
            label = SOURCE_LABELS.get(pinned, pinned)
            if not await self.source_enabled(pinned):
                raise ValueError(f"{label} is disabled in Download order")
            if await self.source_mode() == "single":
                single = await self.single_source()
                if single is not None and single != pinned:
                    raise ValueError(
                        f"Single-source mode allows only {SOURCE_LABELS.get(single, single)}"
                    )
            if not await self._source_usable(pinned):
                raise ValueError(f"{label} is not ready right now")
            sources_to_try = [pinned]
        else:
            sources_to_try = eligible
        chosen_quality = {source: await self._job_quality(source, explicit) for source in PROVIDERS}
        added = 0
        ids = list(dict.fromkeys(track_ids))
        for start in range(0, len(ids), ENQUEUE_CHUNK):
            chunk = ids[start : start + ENQUEUE_CHUNK]
            t_chunk = time.perf_counter()
            async with self.db.session() as s:
                tracks = list(
                    (await s.execute(select(Track).where(Track.source_id.in_(chunk)))).scalars()
                )
                existing_rows = list(
                    (await s.scalars(select(Download).where(Download.source_id.in_(chunk)))).all()
                )
            existing_by_track = _rows_by_track(existing_rows)
            # Search picks and album child jobs have no Track row; a retry runs them from
            # the details on the job itself.
            known = {t.source_id for t in tracks}
            album_jobs = [i for i in existing_by_track if i not in known] if retry else []

            # The library check is one round trip per track; run it concurrently and only
            # for tracks that would actually be queued (never for an active/done row, a
            # track already matched to the library, or when no source is usable).
            to_check: list[Track] = []
            if self.library_has is not None and sources_to_try and check_library:
                for t in tracks:
                    if not t.url or t.target_id is not None:
                        continue
                    existing = existing_by_track.get(t.source_id, [])
                    if _has_active_row(existing):
                        continue
                    if self._retry_candidate(existing, retry, retry_source) is not None:
                        continue
                    to_check.append(t)
            t_read = time.perf_counter()
            in_library = await self._in_library(to_check)
            t_lib = time.perf_counter()

            # One short write transaction per chunk. Another writer (a download worker or
            # a second request) can commit between our fresh read and our commit, which
            # SQLite answers with 'database is locked' or a duplicate key; the chunk is
            # small, so retry it from a new snapshot instead of failing the whole request.
            chunk_added = 0
            chunk_queued: list[str] = []
            delay = ENQUEUE_RETRY_DELAY
            for attempt in range(ENQUEUE_RETRIES + 1):
                try:
                    chunk_added, chunk_queued = await self._write_chunk(
                        tracks,
                        in_library,
                        album_jobs=album_jobs,
                        explicit_quality=explicit,
                        sources_to_try=sources_to_try,
                        chosen_quality=chosen_quality,
                        pinned=pinned is not None,
                        retry=retry,
                        retry_source=retry_source,
                        auto=auto,
                        remaining=None if limit is None else limit - added,
                    )
                    break
                except (IntegrityError, OperationalError) as exc:
                    if attempt >= ENQUEUE_RETRIES:
                        raise
                    log.warning(
                        "Could not write download queue chunk (%s); retrying",
                        exc.__class__.__name__,
                    )
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 1.0)
            added += chunk_added
            if added_out is not None:
                added_out.extend(chunk_queued)
            log.info(
                "Enqueue chunk %d-%d: read %.2fs, library check %.2fs (%d tracks), "
                "write %.2fs, %d queued",
                start,
                start + len(chunk),
                t_read - t_chunk,
                t_lib - t_read,
                len(to_check),
                time.perf_counter() - t_lib,
                chunk_added,
            )
            if progress is not None:
                progress(min(start + len(chunk), len(ids)), added)
        if added:
            self.wake()
        return added

    async def _write_chunk(
        self,
        tracks: list[Track],
        in_library: set[str],
        *,
        album_jobs: list[str],
        explicit_quality: str | None,
        sources_to_try: list[str],
        chosen_quality: dict[str, str],
        pinned: bool,
        retry: bool,
        retry_source: str | None,
        auto: bool,
        remaining: int | None,
    ) -> tuple[int, list[str]]:
        """Queue the tracks of one chunk in a single short write transaction."""
        added = 0
        queued: list[str] = []
        if not tracks and not album_jobs:
            return added, queued
        chunk_ids = list(dict.fromkeys([*(t.source_id for t in tracks), *album_jobs]))
        async with self.db.session() as s:
            # Re-read here: a worker may have claimed a row while the library checks ran.
            fresh_rows = list(
                (await s.scalars(select(Download).where(Download.source_id.in_(chunk_ids)))).all()
            )
            fresh_by_track = _rows_by_track(fresh_rows)
            for t in tracks:
                if remaining is not None and added >= remaining:
                    break
                if not t.url:
                    continue
                existing = fresh_by_track.get(t.source_id, [])
                if _has_active_row(existing):
                    # One track, one job: already active or already downloaded somewhere.
                    continue
                if t.target_id is not None:
                    # Already matched in the library (any source).
                    continue
                if retry and existing:
                    candidate = self._retry_candidate(existing, retry, retry_source)
                    if candidate is not None:
                        await self._reset_row(
                            candidate,
                            t,
                            candidate.source,
                            chosen_quality.get(candidate.source, ""),
                            pinned=candidate.pinned,
                            auto=auto,
                        )
                        added += 1
                        queued.append(t.source_id)
                        continue
                if t.source_id in in_library:
                    continue
                by_source = {r.source: r for r in existing}
                for source in sources_to_try:
                    row = by_source.get(source)
                    if (
                        row is not None
                        and not retry
                        and row.status == "skipped"
                        and row.error == IN_LIBRARY_NOTE
                    ):
                        continue  # the worker found it in the library; re-posting must not redo it
                    if row is not None and row.status in REFUSED_STATUSES:
                        if (
                            row.status == "no_flac"
                            and source == "spotify"
                            and chosen_quality.get("spotify", "flac") != "flac"
                        ):
                            pass  # an explicit non-FLAC quality can still retry Spotify
                        else:
                            continue
                    if row is not None:
                        await self._reset_row(
                            row,
                            t,
                            source,
                            chosen_quality.get(source, ""),
                            pinned=pinned,
                            auto=auto,
                        )
                    else:
                        s.add(
                            Download(
                                source_id=t.source_id,
                                source=source,
                                url=t.url,
                                title=t.title,
                                artists=list(t.artists or []),
                                quality=chosen_quality.get(source, ""),
                                pinned=pinned,
                                auto=auto,
                            )
                        )
                    added += 1
                    queued.append(t.source_id)
                    break
            for source_id in album_jobs:
                if remaining is not None and added >= remaining:
                    break
                candidate = self._retry_candidate(
                    fresh_by_track.get(source_id, []), retry, retry_source
                )
                if candidate is None or candidate.album_group_id is None:
                    continue
                await self._requeue_album_job(s, candidate, explicit_quality, auto=auto)
                added += 1
                queued.append(source_id)
        return added, queued

    async def _requeue_album_job(
        self, session: Any, row: Download, explicit_quality: str | None, *, auto: bool
    ) -> None:
        """Queue a Search pick or album child job again, as the same Tidal track."""
        # Differs from the job's own id when a person chose another version in review.
        tidal_id = row.chosen_candidate_id or row.source_id.removeprefix("tidal:")
        quality = explicit_quality if explicit_quality in TIDAL_QUALITIES else row.quality
        await self._reset_row(
            row, track_from_download(row), row.source, quality, pinned=row.pinned, auto=auto
        )
        row.chosen_candidate_id = row.provider_id = tidal_id
        group = await session.get(AlbumGroup, row.album_group_id)
        if group is None or not group.cancelled:
            return
        # A throttled job in a cancelled group is cancelled again, so move to a live one.
        live = await self._active_album_group(session, group.tidal_album_id)
        if live is None:
            now = utcnow()
            live = AlbumGroup(
                tidal_album_id=group.tidal_album_id,
                title=group.title,
                artist=group.artist,
                year=group.year,
                track_total=group.track_total,
                in_library=group.in_library,
                created_at=now,
                updated_at=now,
            )
            session.add(live)
            await session.flush()
        row.album_group_id = live.id

    def _retry_candidate(
        self,
        existing: list[Download],
        retry: bool,
        retry_source: str | None,
    ) -> Download | None:
        """The most recently updated failed/refused row a retry would re-queue."""
        if not retry or not existing:
            return None
        retry_rows = (
            [r for r in existing if r.source == retry_source.strip().lower()]
            if retry_source
            else existing
        )
        candidate = retry_rows[0] if retry_rows else None
        if (
            candidate is not None
            and candidate.status in ("failed", *REFUSED_STATUSES)
            and candidate.source in PROVIDERS
        ):
            return candidate
        return None

    async def _in_library(self, tracks: list[Track]) -> set[str]:
        """Run the per-track library check concurrently (bounded) for many tracks."""
        check = self.library_has
        if check is None or not tracks:
            return set()
        sem = asyncio.Semaphore(LIBRARY_CHECK_CONCURRENCY)
        found: set[str] = set()

        async def one(t: Track) -> None:
            async with sem:
                try:
                    if await check(t):
                        found.add(t.source_id)
                except Exception:
                    log.warning("Library check failed; queueing %s anyway", t.title)

        await asyncio.gather(*(one(t) for t in tracks))
        return found

    async def choose_candidate(
        self, track_id: str, provider_id: str | None = None, *, skip: bool = False
    ) -> bool:
        """Apply a person's choice from the needs-review list, or skip the row."""
        async with self.db.session() as s:
            rows = (
                await s.scalars(
                    select(Download).where(
                        Download.source_id == track_id,
                        Download.source == "tidal",
                    )
                )
            ).all()
            row = next((r for r in rows if r.status == "needs_review"), None)
            if row is None:
                return False
            now = utcnow()
            if skip:
                row.status = "skipped"
                row.error = "Skipped: not streamable on Tidal"
                row.alternatives = []
                row.chosen_candidate_id = None
                row.updated_at = now
                await self._record_attempt_in_session(s, track_id, "tidal", "skipped", row.error)
                return True
            alts = [
                a
                for a in (row.alternatives or [])
                if isinstance(a, dict) and str(a.get("provider_id")) == provider_id
            ]
            if not alts:
                return False
            row.status = "queued"
            row.error = ""
            row.attempts = []
            row.chosen_candidate_id = provider_id
            row.pinned = True
            row.alternatives = []
            row.started_at = None
            row.updated_at = now
        self.wake()
        return True

    async def _reset_row(
        self,
        row: Download,
        track: Track,
        source: str,
        quality: str,
        *,
        pinned: bool = False,
        auto: bool = False,
    ) -> None:
        row.status, row.error = "queued", ""
        row.quality = quality
        row.pinned = pinned
        row.auto = auto
        row.alternatives = []
        row.candidate_tried = []
        row.chosen_candidate_id = None
        row.updated_at = utcnow()
        row.started_at = None
        row.bytes_done = row.bytes_total_est = row.bitrate = None
        row.provider_id = row.matched_by = row.matched_label = None
        row.match_score = None
        row.file_name = None
        row.url = track.url or row.url
        row.title = track.title
        row.artists = list(track.artists or [])

    async def enqueue_missing(self) -> int:
        """Queue every track that is not in the library yet (manual bulk helper)."""
        async with self.db.session() as s:
            rows = (
                (
                    await s.execute(
                        select(Track.source_id).where(
                            Track.target_id.is_(None), Track.url.is_not(None)
                        )
                    )
                )
                .scalars()
                .all()
            )
        cap = await self.current_auto_limit()
        return await self.enqueue(list(rows), limit=cap if cap > 0 else None)

    # -- album fill -----------------------------------------------------------

    async def current_album_mode(self) -> str:
        from metaphora.db.engine import DbKeyValueStore

        stored = await DbKeyValueStore(self.db, prefix="dl:").get("album_mode")
        return stored if stored in ALBUM_MODES else DEFAULT_ALBUM_MODE

    async def set_album_mode(self, mode: str) -> None:
        from metaphora.db.engine import DbKeyValueStore

        if mode not in ALBUM_MODES:
            raise ValueError("Album mode must be song_only, ask or whole_album")
        await DbKeyValueStore(self.db, prefix="dl:").set("album_mode", mode)

    async def _active_album_group(self, session: Any, tidal_album_id: str) -> AlbumGroup | None:
        groups: list[AlbumGroup] = list(
            (
                await session.scalars(
                    select(AlbumGroup)
                    .where(
                        AlbumGroup.tidal_album_id == tidal_album_id,
                        AlbumGroup.cancelled.is_(False),
                    )
                    .order_by(AlbumGroup.id.desc())
                )
            ).all()
        )
        paused_candidate: AlbumGroup | None = None
        for group in groups:
            active = await session.scalar(
                select(func.count())
                .select_from(Download)
                .where(
                    Download.album_group_id == group.id,
                    Download.status.in_(("queued", "running")),
                )
            )
            if active:
                return group
            if group.paused and paused_candidate is None:
                paused_candidate = group
        return paused_candidate

    async def enqueue_albums(
        self,
        selections: list[AlbumSelection],
        *,
        quality: str | None = None,
        auto: bool = False,
        requeue: bool = False,
    ) -> list[AlbumQueueOutcome]:
        """Queue the missing tracks of each selected release as album child jobs.

        Duplicate guard: an album already queued/downloading reuses its group and
        only adds tracks that are not already in the library or in the queue.
        ``requeue`` also brings back that group's failed and cancelled tracks: right
        for a person's own pick, wrong for album fill, which would undo a cancel.
        """
        outcomes: list[AlbumQueueOutcome] = []
        if not selections:
            return outcomes
        mode = await self.source_mode()
        single = await self.single_source() if mode == "single" else None
        if not await self.source_enabled("tidal"):
            raise ValueError("Album downloads need Tidal enabled in Download order")
        if single is not None and single != "tidal":
            label = SOURCE_LABELS.get(single, single)
            raise ValueError(f"Single-source mode allows only {label}; album fill needs Tidal")
        q = quality if quality in TIDAL_QUALITIES else await self.source_quality("tidal")
        woke = False
        for selection in selections:
            album = selection.album
            if not album.id or not album.tracks:
                continue
            out = AlbumQueueOutcome(
                album_id=album.id,
                title=album.title,
                artist=album.artist,
                year=album.year,
                track_total=len(album.tracks) or album.track_total,
            )
            async with self.db.session() as s:
                group = await self._active_album_group(s, album.id)
                existing_group = group is not None
                to_queue: list[tuple[Any, str, Download | None]] = []
                for tt in album.tracks:
                    if not tt.id or tt.atmos_only:
                        continue
                    if selection.only is not None and tt.id not in selection.only:
                        continue
                    if same_recording(selection.song, selection.matched, tt):
                        continue
                    child_id = f"tidal:{tt.id}"
                    if group is not None:
                        in_group = select(func.count(Download.source_id)).where(
                            Download.album_group_id == group.id,
                            Download.source_id == child_id,
                        )
                        if requeue:
                            in_group = in_group.where(Download.status.in_(SETTLED_STATUSES))
                        if await s.scalar(in_group):
                            out.skipped_existing += 1
                            continue
                    if self.library_has is not None:
                        try:
                            if await self.library_has(
                                track_from_album_track(tt, album, source_id=child_id)
                            ):
                                out.skipped_library += 1
                                continue
                        except Exception:
                            log.warning("Library check failed for album track %s", tt.title)
                    existing = await s.get(Download, (child_id, "tidal"))
                    if existing is not None and existing.status in SETTLED_STATUSES:
                        out.skipped_existing += 1
                        continue
                    duplicate = await s.scalar(
                        select(func.count())
                        .select_from(Download)
                        .where(
                            Download.source == "tidal",
                            Download.provider_id == tt.id,
                            Download.source_id != child_id,
                            Download.status.in_(("queued", "running", "done")),
                        )
                    )
                    if duplicate:
                        out.skipped_existing += 1
                        continue
                    to_queue.append((tt, child_id, existing))
                out.in_library = out.skipped_library
                if group is None and not to_queue:
                    outcomes.append(out)
                    continue
                now = utcnow()
                if group is None:
                    group = AlbumGroup(
                        tidal_album_id=album.id,
                        title=album.title,
                        artist=album.artist,
                        year=album.year,
                        track_total=out.track_total,
                        in_library=out.in_library,
                        created_at=now,
                        updated_at=now,
                    )
                    s.add(group)
                    await s.flush()
                else:
                    group.title = album.title or group.title
                    group.artist = album.artist or group.artist
                    group.year = album.year or group.year
                    group.track_total = out.track_total or group.track_total
                    group.in_library = max(group.in_library, out.in_library)
                    group.updated_at = now
                out.group_id = group.id
                out.existing_group = existing_group
                out.group_paused = bool(group.paused)
                for tt, child_id, existing in to_queue:
                    source_track = track_from_album_track(tt, album, source_id=child_id)
                    if existing is not None:
                        await self._reset_row(existing, source_track, "tidal", q, pinned=True)
                        row = existing
                    else:
                        row = Download(
                            source_id=child_id,
                            source="tidal",
                            url=source_track.url or f"https://tidal.com/track/{tt.id}",
                            title=tt.title,
                            artists=list(tt.artists) or ([album.artist] if album.artist else []),
                            quality=q,
                            pinned=True,
                        )
                        s.add(row)
                    row.album_group_id = group.id
                    row.chosen_candidate_id = tt.id
                    row.provider_id = tt.id
                    row.album = source_track.album or ""
                    row.album_artist = source_track.album_artist
                    row.album_date = source_track.album_date
                    row.album_total = source_track.album_total
                    row.track_number = source_track.track_number
                    row.disc_number = source_track.disc_number
                    row.isrc = source_track.isrc
                    row.duration_ms = source_track.duration_ms
                    row.url = source_track.url or row.url
                    row.title = tt.title
                    row.artists = list(source_track.artists or [])
                    row.status = "queued"
                    row.error = ""
                    row.provider_id = tt.id
                    row.auto = auto
                    row.updated_at = now
                    out.queued += 1
            outcomes.append(out)
            woke = woke or out.queued > 0
        if woke:
            self.wake()
        return outcomes

    async def enqueue_tidal(
        self, kind: str, tidal_id: str, *, quality: str | None = None
    ) -> AlbumQueueOutcome | None:
        """Queue a track or album picked in Search; None when Tidal no longer has it.

        A single track is queued as a one-track pick from its release, so it gets the
        same tags, duplicate guard, group and controls as any other album track.
        """
        if self.tidal is None:
            raise ValueError("Tidal is not configured")
        if kind == "album":
            album = await self.tidal.album(tidal_id)
            if album is None or not album.tracks:
                return None
            picked = album.tracks
        else:
            track = await self.tidal.track(tidal_id)
            if track is None:
                return None
            picked = (track,)
            album = await self.tidal.album(track.album_id) if track.album_id else None
            if album is None:
                album = TidalAlbum(
                    id=track.album_id or f"track-{track.id}",
                    title=track.album or track.title,
                    artist=track.album_artist or track.artist,
                    tracks=picked,
                )
            elif all(t.id != track.id for t in album.tracks):
                album = replace(album, tracks=(*album.tracks, track))
        only = frozenset(t.id for t in picked if t.flac)
        outcomes = await self.enqueue_albums(
            [AlbumSelection(album=album, only=only)], quality=quality, requeue=True
        )
        if not outcomes:
            return None
        out = outcomes[0]
        out.skipped_no_flac = len(picked) - len(only)
        if kind == "track":
            out.title, out.artist = picked[0].title, picked[0].artist
        return out

    async def album_groups(self) -> list[AlbumGroup]:
        async with self.db.session() as s:
            rows = (
                await s.scalars(select(AlbumGroup).order_by(AlbumGroup.id.desc()).limit(100))
            ).all()
        return list(rows)

    async def pause_album_group(self, group_id: int) -> AlbumGroup | None:
        async with self.db.session() as s:
            group = await s.get(AlbumGroup, group_id)
            if group is None:
                return None
            group.paused = True
            group.updated_at = utcnow()
        return group

    async def resume_album_group(self, group_id: int) -> AlbumGroup | None:
        async with self.db.session() as s:
            group = await s.get(AlbumGroup, group_id)
            if group is None:
                return None
            group.paused = False
            group.updated_at = utcnow()
        self.wake()
        return group

    async def cancel_album_group(self, group_id: int) -> AlbumGroup | None:
        """Stop the group's remaining queued jobs; a running job finishes."""
        async with self.db.session() as s:
            group = await s.get(AlbumGroup, group_id)
            if group is None:
                return None
            now = utcnow()
            rows = (
                await s.scalars(
                    select(Download).where(
                        Download.album_group_id == group_id, Download.status == "queued"
                    )
                )
            ).all()
            for row in rows:
                row.status, row.error, row.updated_at = "cancelled", "Album cancelled", now
            group.cancelled = True
            group.paused = False
            group.updated_at = now
        return group

    # -- automatic sync fetch ---------------------------------------------------

    async def auto_follow_enabled(self) -> bool:
        from metaphora.db.engine import DbKeyValueStore

        return await DbKeyValueStore(self.db, prefix="dl:").get("auto_follow") == "1"

    async def set_auto_follow(self, on: bool) -> None:
        from metaphora.db.engine import DbKeyValueStore

        await DbKeyValueStore(self.db, prefix="dl:").set("auto_follow", "1" if on else "0")

    async def auto_paused(self) -> bool:
        from metaphora.db.engine import DbKeyValueStore

        return await DbKeyValueStore(self.db, prefix="dl:").get("auto_paused") == "1"

    async def set_auto_paused(self, paused: bool) -> None:
        from metaphora.db.engine import DbKeyValueStore

        await DbKeyValueStore(self.db, prefix="dl:").set("auto_paused", "1" if paused else "0")

    async def auto_since(self) -> datetime | None:
        from metaphora.db.engine import DbKeyValueStore

        raw = await DbKeyValueStore(self.db, prefix="dl:").get("auto_since")
        if not raw:
            return None
        try:
            value = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

    async def auto_last(self) -> dict[str, Any] | None:
        import json

        from metaphora.db.engine import DbKeyValueStore

        raw = await DbKeyValueStore(self.db, prefix="dl:").get("auto_last")
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def auto_fetch(self) -> dict[str, Any]:
        """Queue tracks first seen after auto was turned on and never queued before.

        Never touches the pre-existing backlog: only tracks whose ``first_seen`` is
        at or after the moment auto was enabled, with no download row of any status.
        """
        import json

        from metaphora.db.engine import DbKeyValueStore

        store = DbKeyValueStore(self.db, prefix="dl:")
        if not await self.auto_enabled() or await self.auto_paused():
            return {"queued": 0, "albums": 0, "album_tracks": 0, "skipped": "off"}
        since = await self.auto_since()
        if since is None:
            since = utcnow()
            await store.set("auto_since", since.isoformat())
            baseline: dict[str, Any] = {
                "at": since.isoformat(),
                "queued": 0,
                "albums": 0,
                "album_tracks": 0,
            }
            await store.set("auto_last", json.dumps(baseline))
            return {"queued": 0, "albums": 0, "album_tracks": 0, "skipped": "no baseline"}
        async with self.db.session() as s:
            rows = (
                await s.scalars(
                    select(Track.source_id)
                    .where(
                        Track.target_id.is_(None),
                        Track.url.is_not(None),
                        Track.first_seen >= since,
                        ~select(Download.source_id)
                        .where(Download.source_id == Track.source_id)
                        .exists(),
                    )
                    .order_by(Track.first_seen, Track.source_id)
                )
            ).all()
        cap = await self.current_auto_limit()
        ids = list(rows)[: cap if cap > 0 else None]
        added: list[str] = []
        queued = await self.enqueue(ids, auto=True, added_out=added) if ids else 0
        album_tracks = 0
        albums = 0
        if added and await self.current_album_mode() == "whole_album" and self.tidal is not None:
            selections: list[AlbumSelection] = []
            for track_id in added:
                async with self.db.session() as s:
                    track = await s.get(Track, track_id)
                if track is None:
                    continue
                try:
                    outcome = await self.tidal.resolve(track)
                    if outcome.status != "matched" or outcome.match is None:
                        continue
                    releases = await self.tidal.releases_for(track, outcome.match.track)
                except TidalError:
                    continue
                album = choose_default_release(
                    releases, outcome.match.track.album_id or None, track.album or ""
                )
                if album is not None:
                    selections.append(
                        AlbumSelection(album=album, song=track, matched=outcome.match.track)
                    )
            if selections:
                try:
                    results = await self.enqueue_albums(selections, auto=True)
                except ValueError:
                    results = []
                albums = len([r for r in results if r.queued > 0])
                album_tracks = sum(r.queued for r in results)
        payload: dict[str, Any] = {
            "at": utcnow().isoformat(),
            "queued": queued,
            "albums": albums,
            "album_tracks": album_tracks,
        }
        await store.set("auto_last", json.dumps(payload))
        return payload

    async def enqueue_fallback(self, track_id: str, after_source: str) -> bool:
        """After a provider refuses, queue the next enabled provider for the track.

        At most one attempt per source per track: an existing row for the next
        source is never reset here (only a person's explicit retry does that).
        In single-source mode no other source is ever queued.
        """
        if await self.source_mode() == "single":
            return False
        order = await self.source_order()
        eligible = await self.eligible_sources()
        if after_source not in order:
            return False
        index = order.index(after_source)
        # Try the next enabled source in the chain; if a legacy row started
        # mid-chain, fall back to the remaining untried sources too.
        ordered = order[index + 1 :] + order[:index]
        candidates = [s for s in ordered if s in eligible]
        if not candidates:
            return False
        candidate_quality = {s: await self._job_quality(s) for s in candidates}
        created = False
        try:
            async with self.db.session() as s:
                track = await s.get(Track, track_id)
                if track is None or track.target_id is not None:
                    return False
                existing = list(
                    (await s.scalars(select(Download).where(Download.source_id == track_id))).all()
                )
                if any(r.status in ("queued", "running", "done") for r in existing):
                    return False
                if any(r.pinned for r in existing):
                    return False  # a chosen source job never falls back automatically
                tried = {r.source for r in existing}
                source = next((s for s in candidates if s not in tried), None)
                if source is None:
                    return False  # one attempt per source per track, all tried
                quality = candidate_quality[source]
                chain: list[Any] = []
                auto_queued = False
                for r in existing:
                    att = r.attempts if isinstance(r.attempts, list) else []
                    if len(att) > len(chain):
                        chain = [dict(e) for e in att if isinstance(e, dict)]
                    if r.auto:
                        auto_queued = True
                s.add(
                    Download(
                        source_id=track.source_id,
                        source=source,
                        url=track.url or "",
                        title=track.title,
                        artists=list(track.artists or []),
                        quality=quality,
                        attempts=chain,
                        auto=auto_queued,
                    )
                )
                created = True
        except IntegrityError:
            return False
        if created:
            self.wake()
        return created

    # -- pause state (per provider) ---------------------------------------------

    async def pause_state(self, source: str = "spotify") -> PauseState | None:
        """When this provider resumes, why it is paused and which key holds it."""
        from metaphora.db.engine import DbKeyValueStore

        store = DbKeyValueStore(self.db, prefix="dl:")
        keys = [f"{source}:paused_until"]
        if source == "spotify":
            keys.append("paused_until")  # legacy global pause key
        now = datetime.now(UTC)
        latest: PauseState | None = None
        for key in keys:
            raw = await store.get(key)
            if not raw:
                continue
            try:
                until = datetime.fromisoformat(raw)
            except ValueError:
                continue
            if until.tzinfo is None:
                until = until.replace(tzinfo=UTC)
            if until <= now or (latest is not None and until <= latest.until):
                continue
            if key == f"{source}:paused_until":
                reason = await self._pause_reason(store, source)
            else:
                reason = PAUSE_LEGACY
            latest = PauseState(until=until, reason=reason)
        return latest

    async def _pause_reason(self, store: Any, source: str) -> str:
        """Why the per-source pause key is set; infers it for keys written before reasons."""
        explicit = await store.get(f"{source}:pause_reason")
        if explicit in (PAUSE_MANUAL, PAUSE_RATE_LIMIT):
            return str(explicit)
        raw = await store.get(f"{source}:pause_streak")
        if raw is None and source == "spotify":
            raw = await store.get("pause_streak")
        try:
            streak = int(raw or 0)
        except ValueError:
            streak = 0
        return PAUSE_RATE_LIMIT if streak > 0 else PAUSE_MANUAL

    async def paused_until(self, source: str = "spotify") -> datetime | None:
        """When this provider's downloads resume, if it is paused."""
        state = await self.pause_state(source)
        return state.until if state is not None else None

    async def _pause(self, source: str = "spotify") -> datetime:
        """Back off after a throttle: 15 min first, doubling on repeats (max 6 h)."""
        from metaphora.db.engine import DbKeyValueStore

        # Serialised so several workers hitting the same throttle together see the
        # pause the first one wrote and advance the streak only once.
        async with self._pause_lock:
            store = DbKeyValueStore(self.db, prefix="dl:")
            current = await self.paused_until(source)
            if current is not None:
                return current  # several workers hit the same throttle together: one pause
            try:
                raw = await store.get(f"{source}:pause_streak")
                if raw is None and source == "spotify":
                    raw = await store.get("pause_streak")
                streak = int(raw or 0)
            except ValueError:
                streak = 0
            seconds = min(self.DEFAULT_PAUSE * (2**streak), self.MAX_PAUSE)
            until = datetime.now(UTC) + timedelta(seconds=seconds)
            await store.set(f"{source}:paused_until", until.isoformat())
            await store.set(f"{source}:pause_reason", PAUSE_RATE_LIMIT)
            await store.set(f"{source}:pause_streak", str(streak + 1))
            return until

    async def pause(self, source: str, minutes: int) -> datetime:
        """Pause one provider's queue for ``minutes`` (never shortens an existing pause)."""
        from metaphora.db.engine import DbKeyValueStore

        if source not in PROVIDERS:
            raise ValueError("Unknown download source")
        until = datetime.now(UTC) + timedelta(minutes=minutes)
        current = await self.paused_until(source)
        if current is not None and current >= until:
            return current
        store = DbKeyValueStore(self.db, prefix="dl:")
        await store.set(f"{source}:paused_until", until.isoformat())
        await store.set(f"{source}:pause_reason", PAUSE_MANUAL)
        return until

    async def resume(self, source: str) -> None:
        """Clear a pause (auto or manual) for one provider."""
        from metaphora.db.engine import DbKeyValueStore

        if source not in PROVIDERS:
            raise ValueError("Unknown download source")
        store = DbKeyValueStore(self.db, prefix="dl:")
        await store.set(f"{source}:paused_until", None)
        await store.set(f"{source}:pause_reason", None)
        await store.set(f"{source}:pause_streak", None)
        if source == "spotify":
            await store.set("paused_until", None)
            await store.set("pause_streak", None)

    async def cancel_queued(self, track_id: str | None = None, source: str | None = None) -> int:
        """Cancel queued rows (never running jobs); rows stay for audit.

        With no ``track_id`` every queued row is cancelled. Returns how many changed.
        """
        async with self._claim_lock:
            async with self.db.session() as s:
                stmt = select(Download).where(Download.status == "queued")
                if track_id is not None:
                    stmt = stmt.where(Download.source_id == track_id)
                if source is not None:
                    stmt = stmt.where(Download.source == source)
                rows = list((await s.scalars(stmt)).all())
                now = utcnow()
                for row in rows:
                    row.status = "cancelled"
                    row.error = CANCELLED_BY_USER
                    row.updated_at = now
                    row.started_at = None
            return len(rows)

    async def _hourly_used(self) -> int:
        since = utcnow() - timedelta(hours=1)
        async with self.db.session() as s:
            count = await s.scalar(
                select(func.count())
                .select_from(Download)
                .where(Download.source == "tidal", Download.started_at >= since)
            )
        return int(count or 0)

    async def tidal_cap_reached(self) -> bool:
        cap = self.settings.tidal_hourly_cap
        if cap <= 0:
            return False
        return await self._hourly_used() >= cap

    async def current_workers(self) -> int:
        from metaphora.db.engine import DbKeyValueStore

        stored = await DbKeyValueStore(self.db, prefix="dl:").get("workers")
        try:
            value = int(stored) if stored is not None else self.settings.download_workers
        except ValueError:
            value = self.settings.download_workers
        return max(1, min(self.MAX_WORKERS, value))

    async def set_workers(self, workers: int) -> None:
        from metaphora.db.engine import DbKeyValueStore

        await DbKeyValueStore(self.db, prefix="dl:").set(
            "workers", str(max(1, min(self.MAX_WORKERS, workers)))
        )

    async def current_tidal_concurrency(self) -> int:
        from metaphora.db.engine import DbKeyValueStore

        stored = await DbKeyValueStore(self.db, prefix="dl:").get("tidal_concurrency")
        try:
            value = int(stored) if stored is not None else self.settings.tidal_concurrency
        except ValueError:
            value = self.settings.tidal_concurrency
        return max(1, min(self.MAX_WORKERS, value))

    async def set_tidal_concurrency(self, workers: int) -> None:
        from metaphora.db.engine import DbKeyValueStore

        await DbKeyValueStore(self.db, prefix="dl:").set(
            "tidal_concurrency", str(max(1, min(self.MAX_WORKERS, workers)))
        )

    async def current_auto_limit(self) -> int:
        from metaphora.db.engine import DbKeyValueStore

        stored = await DbKeyValueStore(self.db, prefix="dl:").get("auto_limit")
        try:
            return max(0, int(stored)) if stored is not None else self.settings.download_auto_limit
        except ValueError:
            return self.settings.download_auto_limit

    async def set_auto_limit(self, limit: int) -> None:
        from metaphora.db.engine import DbKeyValueStore

        await DbKeyValueStore(self.db, prefix="dl:").set("auto_limit", str(max(0, limit)))

    async def current_quality(self) -> str:
        from metaphora.db.engine import DbKeyValueStore

        stored = await DbKeyValueStore(self.db, prefix="dl:").get("quality")
        return stored if stored in QUALITIES else self.settings.download_quality

    async def set_quality(self, quality: str) -> None:
        from metaphora.db.engine import DbKeyValueStore

        await DbKeyValueStore(self.db, prefix="dl:").set("quality", quality)

    async def auto_enabled(self) -> bool:
        from metaphora.db.engine import DbKeyValueStore

        stored = await DbKeyValueStore(self.db, prefix="dl:").get("auto")
        if stored is None:
            return self.settings.download_auto
        return stored == "1"

    async def set_auto(self, on: bool) -> None:
        from metaphora.db.engine import DbKeyValueStore

        store = DbKeyValueStore(self.db, prefix="dl:")
        if on:
            was_on = await self.auto_enabled()
            if not was_on or await store.get("auto_since") is None:
                # Only tracks first seen from now on may be auto-fetched; the existing
                # backlog never is.
                await store.set("auto_since", utcnow().isoformat())
            await store.set("auto", "1")
        else:
            await store.set("auto", "0")

    async def jobs(self, limit: int = 200) -> list[Download]:
        async with self.db.session() as s:
            rows = (
                (
                    await s.execute(
                        select(Download).order_by(Download.updated_at.desc()).limit(limit)
                    )
                )
                .scalars()
                .all()
            )
        return list(rows)

    # -- worker ---------------------------------------------------------------

    async def _worker(self, index: int) -> None:
        while not self._stop.is_set():
            if index >= await self.current_workers():
                await asyncio.sleep(0.5)
                continue
            job = await self._next_job()
            if job is None:
                await asyncio.sleep(0.25)
                continue
            try:
                await self._run_job(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # one bad job must not take the pool down
                log.exception("Download worker failed")
                await self._finish(job, "failed", error=f"{exc.__class__.__name__}: {exc}")
            finally:
                if job.source == "tidal":
                    self._tidal_inflight = max(0, self._tidal_inflight - 1)
            gap = self.settings.download_gap_seconds
            if gap > 0:
                await asyncio.sleep(gap)

    async def _next_job(self) -> Download | None:
        async with self._claim_lock:
            eligible = await self.eligible_sources()
            mode = await self.source_mode()
            single = await self.single_source() if mode == "single" else None
            async with self.db.session() as s:
                paused_groups = set(
                    (
                        await s.scalars(select(AlbumGroup.id).where(AlbumGroup.paused.is_(True)))
                    ).all()
                )
                rows = list(
                    (
                        await s.scalars(
                            select(Download)
                            .where(Download.status == "queued")
                            .order_by(Download.created_at)
                        )
                    ).all()
                )
                now = utcnow()
                tidal_limit: int | None = None
                for row in rows:
                    if row.album_group_id is not None and row.album_group_id in paused_groups:
                        continue
                    source = row.source or "spotify"
                    if mode == "single" and single is not None and source != single:
                        label = SOURCE_LABELS.get(single, single)
                        reason = (
                            f"Refused: single-source mode allows only {label}"
                            f" ({SOURCE_LABELS.get(source, source)} is blocked)"
                        )
                        row.status, row.error, row.updated_at = "blocked", reason, now
                        row.started_at = None
                        await self._record_attempt_in_session(
                            s, row.source_id, source, "blocked", reason
                        )
                        continue
                    if source not in eligible:
                        continue
                    if source == "tidal":
                        if tidal_limit is None:
                            tidal_limit = await self.current_tidal_concurrency()
                        if self._tidal_inflight >= tidal_limit:
                            continue
                        if not self._tidal_gap_elapsed(now):
                            continue
                        if await self.tidal_cap_reached():
                            continue
                        self._tidal_inflight += 1
                        self._last_tidal_started = now
                    row.status, row.updated_at, row.started_at = "running", now, now
                    row.bytes_done, row.bytes_total_est, row.bitrate = 0, None, None
                    return row
            return None

    async def _release_tidal_slot(self, job: Download) -> None:
        """A job skipped before any Tidal request must not use the hourly cap or the gap."""
        if self._last_tidal_started == job.started_at:
            self._last_tidal_started = None
        async with self.db.session() as s:
            row = await s.get(Download, (job.source_id, job.source))
            if row is not None:
                row.started_at = None

    def _tidal_gap_elapsed(self, now: datetime) -> bool:
        if self._last_tidal_started is None:
            return True
        return (now - self._last_tidal_started).total_seconds() >= self.settings.tidal_gap_seconds

    async def _run_job(self, job: Download) -> None:
        if (job.source or "spotify") == "tidal":
            await self._run_job_tidal(job)
        else:
            await self._run_job_spotify(job)

    # -- Spotify path (unchanged behaviour) --------------------------------------

    async def _run_job_spotify(self, job: Download) -> None:
        if self.library_has is not None:
            try:
                async with self.db.session() as s:
                    track = await s.get(Track, job.source_id)
                if track is not None and await self.library_has(track):
                    await self._finish(job, "skipped", error=IN_LIBRARY_NOTE)
                    return
            except Exception:
                log.warning("Library check failed before Spotify download; continuing")
        cmd = [
            str(self.bin_path),
            "--audio-quality",
            job.quality,
            "--credentials",
            str(self.credentials),
            "--output-template",
            "{artist} - {title}.{ext}",
            "-o",
            str(self.settings.inbox_dir),
            job.url,
        ]
        log.info("Downloading %s (%s)", job.title, job.quality)
        duration_ms = await self._duration_ms(job.source_id)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=self._env(),
            )
        except OSError as exc:
            await self._finish_and_fallback(job, "failed", f"{exc.__class__.__name__}: {exc}")
            return
        stdout = proc.stdout
        assert stdout is not None
        lines: list[str] = []

        async def read_output() -> None:
            while True:
                raw = await stdout.readline()
                if not raw:
                    return
                line = raw.decode(errors="replace").strip()
                if not line:
                    continue
                lines.append(line)
                bitrate = _parse_bitrate(line)
                if bitrate is not None:
                    est = bitrate * duration_ms // 8000 if duration_ms else None
                    await self._update_progress(
                        job.source_id, source=job.source, total=est, bitrate=bitrate
                    )

        async def poll_part() -> None:
            while True:
                await asyncio.sleep(1.0)
                part = self._current_part()
                if part is not None:
                    try:
                        size = part.stat().st_size
                    except OSError:
                        continue
                    await self._update_progress(job.source_id, source=job.source, done=size)

        reader = asyncio.create_task(read_output())
        poller = asyncio.create_task(poll_part())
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

        if timed_out:
            await self._finish_and_fallback(
                job, "failed", f"timed out after {self.settings.download_timeout}s"
            )
            return
        if proc.returncode != 0:
            detail = str(lines[-1])[:500] if lines else f"exit {proc.returncode}"
            if is_no_flac_error(job.quality, detail) or (
                job.quality == "flac" and any(is_no_flac_error(job.quality, line) for line in lines)
            ):
                await self._finish_and_fallback(
                    job,
                    "no_flac",
                    "No FLAC on Spotify (only lower quality is offered)",
                )
                return
            if any(is_rate_limit_error(line) for line in [detail, *lines]):
                until = await self._pause("spotify")
                log.warning(
                    "Spotify is throttling downloads; pausing Spotify until %s",
                    until.astimezone().strftime("%H:%M"),
                )
                await self._finish_and_fallback(
                    job,
                    "rate_limited",
                    "Spotify is rate limiting downloads — paused; trying the next source",
                )
                return
            await self._finish_and_fallback(job, "failed", detail)
            return
        newest = self._find_output(job)
        if newest is None:
            await self._finish_and_fallback(job, "failed", "binary finished but produced no file")
            return
        size = newest.stat().st_size
        await self._finish(job, "done", file_name=newest.name, bytes_done=size)

    # -- Tidal path ------------------------------------------------------------

    async def _run_job_tidal(self, job: Download) -> None:
        tidal = self.tidal
        if tidal is None:
            await self._finish(job, "failed", error="Tidal is not configured")
            return
        async with self.db.session() as s:
            track = await s.get(Track, job.source_id)
        if track is None:
            if job.album_group_id is not None:
                # Album child jobs have no row in ``tracks``: verify and tag against
                # the Tidal album track metadata stored on the job itself.
                track = track_from_download(job)
            else:
                await self._finish(job, "failed", error="Track no longer exists")
                return
        if self.library_has is not None:
            try:
                if await self.library_has(track):
                    await self._release_tidal_slot(job)  # a library skip is not a Tidal download
                    await self._finish(job, "skipped", error=IN_LIBRARY_NOTE)
                    return
            except Exception:
                log.warning("Library check failed before Tidal download; continuing")
        if job.chosen_candidate_id:
            try:
                chosen_track = await tidal.track(job.chosen_candidate_id)
            except TidalRateLimited as exc:
                until = await self._pause("tidal")
                log.warning(
                    "Tidal is rate limiting; pausing Tidal until %s (%s)",
                    until.astimezone().strftime("%H:%M"),
                    exc,
                )
                await self._throttled(
                    job,
                    "Tidal is rate limiting requests — paused; trying the next source",
                    "Paused: Tidal is rate limiting requests — will retry.",
                )
                return
            except TidalUnauthorized as exc:
                until = await self._pause("tidal")
                log.warning(
                    "Tidal authorization problem; pausing Tidal until %s (%s)",
                    until.astimezone().strftime("%H:%M"),
                    exc,
                )
                await self._requeue(
                    job, "Paused: Tidal session needs attention — sign in to Tidal in Setup."
                )
                return
            except TidalError as exc:
                await self._finish_and_fallback(job, "failed", str(exc)[:500])
                return
            if chosen_track is None:
                await self._finish_and_fallback(
                    job, "failed", "Chosen Tidal version no longer exists"
                )
                return
            match = TidalMatch(chosen_track.id, "chosen", 100.0, chosen_track)
        else:
            try:
                outcome = await tidal.resolve(track)
            except TidalRateLimited as exc:
                until = await self._pause("tidal")
                log.warning(
                    "Tidal is rate limiting; pausing Tidal until %s (%s)",
                    until.astimezone().strftime("%H:%M"),
                    exc,
                )
                await self._throttled(
                    job,
                    "Tidal is rate limiting requests — paused; trying the next source",
                    "Paused: Tidal is rate limiting requests — will retry.",
                )
                return
            except TidalUnauthorized as exc:
                until = await self._pause("tidal")
                log.warning(
                    "Tidal authorization problem; pausing Tidal until %s (%s)",
                    until.astimezone().strftime("%H:%M"),
                    exc,
                )
                await self._requeue(
                    job, "Paused: Tidal session needs attention — sign in to Tidal in Setup."
                )
                return
            except TidalError as exc:
                await self._finish_and_fallback(job, "failed", str(exc)[:500])
                return

            record = record_from_outcome(track.source_id, outcome)
            if record is not None:
                await upsert_record(self.db, record)

            if outcome.status == "already_in_library":
                await self._finish(job, "skipped", error=outcome.reason or "Already in the library")
                return
            if outcome.status in ("not_found", "no_match"):
                await self._finish_and_fallback(job, outcome.status, f"Tidal: {outcome.reason}")
                return
            resolved = outcome.match
            if resolved is None:
                await self._finish_and_fallback(job, "failed", "Tidal resolved without a track")
                return
            match = resolved

        tried: list[dict[str, Any]] = [
            e for e in (job.candidate_tried or []) if isinstance(e, dict) and e.get("provider_id")
        ]
        tried_ids = {str(e["provider_id"]) for e in tried}
        switched: list[str] = []

        async def handle_not_streamable(current: TidalMatch) -> bool:
            """Record this refused copy; True means retry with the new ``match``."""
            nonlocal match
            pid = current.provider_id
            reason = "Tidal won't stream this track — licensed elsewhere"
            if pid not in tried_ids:
                tried_ids.add(pid)
                tried.append({"provider_id": pid, "status": "not_streamable", "reason": reason})
                await self._save_tidal_review(job, tried=tried)
            try:
                alts = await tidal.alternatives(track, exclude_ids=tried_ids)
            except TidalRateLimited as exc:
                until = await self._pause("tidal")
                log.warning(
                    "Tidal is rate limiting while finding versions; pausing until %s (%s)",
                    until.astimezone().strftime("%H:%M"),
                    exc,
                )
                await self._throttled(
                    job,
                    "Tidal is rate limiting requests — paused; trying the next source",
                    "Paused: Tidal is rate limiting requests — will retry.",
                )
                return False
            except TidalUnauthorized as exc:
                until = await self._pause("tidal")
                log.warning(
                    "Tidal authorization problem while finding versions; pausing until %s (%s)",
                    until.astimezone().strftime("%H:%M"),
                    exc,
                )
                await self._requeue(
                    job, "Paused: Tidal session needs attention — sign in to Tidal in Setup."
                )
                return False
            except TidalError:
                alts = []
            auto = [a for a in alts if a.same_recording]
            if auto:
                nxt = auto[0]
                switched.append(
                    f"used {current.track.album or current.provider_id} version "
                    f"{pid} → {nxt.track.id}, same ISRC"
                )
                match = TidalMatch(nxt.track.id, "isrc", 100.0, nxt.track)
                return True
            different = [a for a in alts if not a.same_recording]
            if different:
                payload = [
                    {
                        "provider_id": a.track.id,
                        "title": a.track.title,
                        "artist": a.track.artist,
                        "album": a.track.album,
                        "duration_s": a.track.duration_s,
                        "isrc": a.track.isrc,
                        "quality": a.track.audio_quality,
                        "same_recording": False,
                        "reason": a.reason,
                    }
                    for a in different
                ]
                await self._save_tidal_review(job, tried=tried, alternatives=payload)
                word = "version" if len(payload) == 1 else "versions"
                await self._finish(
                    job, "needs_review", f"Not streamable on Tidal — {len(payload)} other {word}"
                )
                return False
            await self._finish_and_fallback(job, "not_streamable", reason)
            return False

        quality = job.quality if job.quality in TIDAL_QUALITIES else await self.tidal_quality()
        staging = self._staging_dir(job)

        async def on_progress(done: int, total: int | None, bitrate: int | None) -> None:
            await self._update_progress(
                job.source_id, source=job.source, done=done, total=total, bitrate=bitrate
            )

        for _attempt in range(10):
            # Check and claim the Tidal id together, so two workers that resolved
            # different source tracks to one Tidal track cannot both download it.
            async with self._match_lock:
                duplicate = await self._other_tidal_row(job, match.provider_id)
                if duplicate is None:
                    await self._update_match(
                        job,
                        provider_id=match.provider_id,
                        matched_by=match.method,
                        score=match.score,
                        label=match.label,
                    )
            if duplicate is not None:
                await self._finish(
                    job, "skipped", error=f"Same Tidal track as {duplicate} ({match.provider_id})"
                )
                return
            # A sibling may have been throttled while this job was resolving.
            if await self.paused_until("tidal") is not None:
                await self._requeue(job, "Tidal is paused; waiting to resume")
                return
            try:
                result = await tidal.download(track, match, quality, staging, on_progress)
            except Exception as exc:
                shutil.rmtree(staging, ignore_errors=True)
                await self._finish_and_fallback(job, "failed", f"{exc.__class__.__name__}: {exc}")
                return
            if result.status == "done" and result.path is not None:
                dest = self._move_to_inbox(result.path)
                shutil.rmtree(staging, ignore_errors=True)
                if dest is None:
                    await self._finish_and_fallback(
                        job, "failed", "could not move the file into the inbox"
                    )
                    return
                note = f"ISRC {result.got_isrc or 'none'}"
                if result.expected_isrc:
                    note += f" (expected {result.expected_isrc})"
                if result.sample_rate and result.bits:
                    note += f"; FLAC {result.sample_rate / 1000:.1f} kHz/{result.bits}-bit"
                if switched:
                    note = f"{switched[-1]}; {note}"
                size = dest.stat().st_size
                await self._finish(
                    job, "done", error=note[:500], file_name=dest.name, bytes_done=size
                )
                return
            shutil.rmtree(staging, ignore_errors=True)
            if result.status == "not_streamable" or not match.track.streamable:
                if await handle_not_streamable(match):
                    continue
                return
            if result.status == "no_flac":
                await self._finish_and_fallback(
                    job, "no_flac", "No FLAC on Tidal (only AAC is offered)"
                )
                return
            if result.status == "not_found":
                await self._finish_and_fallback(job, "not_found", f"Tidal: {result.reason}")
                return
            if result.status == "no_match":
                await self._finish_and_fallback(job, "no_match", f"Tidal: {result.reason}")
                return
            if result.status == "rate_limited":
                until = await self._pause("tidal")
                log.warning(
                    "Tidal is rate limiting downloads; pausing Tidal until %s (%s)",
                    until.astimezone().strftime("%H:%M"),
                    result.reason,
                )
                await self._throttled(
                    job,
                    "Tidal is rate limiting downloads — paused; trying the next source",
                    "Paused: Tidal is rate limiting downloads — will retry.",
                )
                return
            if result.status == "auth_error":
                until = await self._pause("tidal")
                log.warning(
                    "Tidal session problem; pausing Tidal until %s (%s)",
                    until.astimezone().strftime("%H:%M"),
                    result.reason,
                )
                await self._requeue(
                    job, "Paused: Tidal session needs attention — sign in to Tidal in Setup."
                )
                return
            await self._finish_and_fallback(job, "failed", result.reason or "Tidal download failed")
            return
        shutil.rmtree(staging, ignore_errors=True)
        await self._finish_and_fallback(
            job, "failed", "Tidal: tried every alternative version without success"
        )

    def _staging_dir(self, job: Download) -> Path:
        assert self.settings.inbox_dir is not None
        safe = re.sub(r"[^A-Za-z0-9_-]", "_", f"{job.source}-{job.source_id}")[:80]
        return self.settings.inbox_dir / ".tidal-work" / f"{safe}-{uuid.uuid4().hex[:8]}"

    def _move_to_inbox(self, path: Path) -> Path | None:
        assert self.settings.inbox_dir is not None
        dest = self.settings.inbox_dir / path.name
        try:
            if dest.exists():
                dest.unlink()
            os.replace(path, dest)
            return dest
        except OSError as exc:
            log.warning("Could not move %s into the inbox: %s", path.name, exc)
            return None

    async def _other_tidal_row(self, job: Download, provider_id: str) -> str | None:
        async with self.db.session() as s:
            rows = (
                await s.scalars(
                    select(Download).where(
                        Download.source == "tidal",
                        Download.provider_id == provider_id,
                        Download.source_id != job.source_id,
                        Download.status.in_(("queued", "running", "done")),
                    )
                )
            ).all()
        return rows[0].source_id if rows else None

    async def _update_match(
        self,
        job: Download,
        *,
        provider_id: str,
        matched_by: str,
        score: float,
        label: str,
    ) -> None:
        async with self.db.session() as s:
            row = await s.get(Download, (job.source_id, job.source))
            if row is None:
                return
            row.provider_id = provider_id
            row.matched_by = matched_by
            row.match_score = score
            row.matched_label = label[:500]
            row.updated_at = utcnow()

    async def _save_tidal_review(
        self,
        job: Download,
        *,
        tried: list[dict[str, Any]] | None = None,
        alternatives: list[dict[str, Any]] | None = None,
    ) -> None:
        async with self.db.session() as s:
            row = await s.get(Download, (job.source_id, job.source))
            if row is None:
                return
            if tried is not None:
                row.candidate_tried = tried
            if alternatives is not None:
                row.alternatives = alternatives
            row.updated_at = utcnow()

    # -- shared helpers ---------------------------------------------------------

    async def _duration_ms(self, source_id: str) -> int | None:
        async with self.db.session() as s:
            row = await s.get(Track, source_id)
            return row.duration_ms if row is not None else None

    async def _update_progress(
        self,
        source_id: str,
        *,
        source: str = "spotify",
        done: int | None = None,
        total: int | None = None,
        bitrate: int | None = None,
    ) -> None:
        async with self.db.session() as s:
            row = await s.get(Download, (source_id, source))
            if row is None:
                return
            if done is not None:
                row.bytes_done = done
            if total is not None:
                row.bytes_total_est = total
            if bitrate is not None:
                row.bitrate = bitrate

    def _current_part(self) -> Path | None:
        assert self.settings.inbox_dir is not None
        parts = [
            p
            for p in self.settings.inbox_dir.iterdir()
            if p.is_file() and not p.name.startswith(".") and p.name.endswith(".part")
        ]
        return max(parts, key=lambda p: p.stat().st_mtime, default=None)

    def _find_output(self, job: Download) -> Path | None:
        """Pick the file this job produced, even when several workers finish together."""
        assert self.settings.inbox_dir is not None
        files = [
            p
            for p in self.settings.inbox_dir.iterdir()
            if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".part")
        ]
        # Forget names that have left the inbox so the set does not grow forever.
        self._claimed_files &= {p.name for p in files}
        unclaimed = [p for p in files if p.name not in self._claimed_files]
        pool = unclaimed or files
        if not pool:
            return None
        match = job.title.casefold()
        titled = [p for p in pool if match and match in p.name.casefold()]
        picked = max(titled or pool, key=lambda p: p.stat().st_mtime)
        self._claimed_files.add(picked.name)
        return picked

    async def _finish_and_fallback(self, job: Download, status: str, error: str = "") -> None:
        """Settle this source's row, then try the next enabled source (once each)."""
        await self._finish(job, status, error=error[:500])
        if not job.pinned:
            await self.enqueue_fallback(job.source_id, job.source or "spotify")

    async def _throttled(self, job: Download, message: str, note: str) -> None:
        """After a throttle: settle or fall back, and keep the job queued if nothing can.

        Without a fallback source (single-source mode or a pinned job) the row would
        otherwise stay refused as ``rate_limited`` for good; requeue it so it runs
        once the source's pause expires.
        """
        source = job.source or "spotify"
        await self._finish(job, "rate_limited", error=message[:500])
        fallback = False
        if not job.pinned:
            fallback = await self.enqueue_fallback(job.source_id, source)
        if not fallback:
            await self._requeue(job, note)

    async def _requeue(self, job: Download, note: str) -> None:
        async with self.db.session() as s:
            row = await s.get(Download, (job.source_id, job.source))
            if row is None:
                return
            if row.album_group_id is not None:
                group = await s.get(AlbumGroup, row.album_group_id)
                if group is not None and group.cancelled:
                    row.status, row.error, row.updated_at = "cancelled", "Album cancelled", utcnow()
                    row.started_at = None
                    return
            row.status, row.error, row.updated_at = "queued", note, utcnow()
            row.started_at = None
            row.bytes_done = row.bytes_total_est = row.bitrate = None

    async def _finish(
        self,
        job: Download,
        status: str,
        error: str = "",
        file_name: str | None = None,
        *,
        bytes_done: int | None = None,
    ) -> None:
        if status not in ("queued", "running", "done", "skipped") and not error.startswith(
            "Paused:"
        ):
            source = job.source or "spotify"
            if job.pinned:
                label = SOURCE_LABELS.get(source, source)
                note = f" (chosen source: only {label}; no fallback)"
                if note not in error:
                    error = f"{error[: max(0, 500 - len(note))]}{note}".strip()
            note = await self._single_mode_note(source)
            if note and note not in error:
                error = f"{error[: max(0, 500 - len(note))]}{note}".strip()
        async with self.db.session() as s:
            row = await s.get(Download, (job.source_id, job.source))
            if row is None:
                return
            row.status, row.error = status, error
            row.file_name = file_name
            if bytes_done is not None:
                row.bytes_done = bytes_done
                if row.bytes_total_est is None:
                    row.bytes_total_est = bytes_done
            row.updated_at = utcnow()
            await self._record_attempt_in_session(
                s, job.source_id, job.source or "spotify", status, error
            )
        if status == "done":
            from metaphora.db.engine import DbKeyValueStore

            store = DbKeyValueStore(self.db, prefix="dl:")
            source = job.source or "spotify"
            await store.set(f"{source}:pause_streak", None)
            if source == "spotify":
                await store.set("pause_streak", None)
        log.info("Download %s [%s]: %s %s", job.title, job.source, status, error or file_name or "")
