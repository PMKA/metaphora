"""Provider-aware downloads: Tidal (tiddl) first, Spotify (spotify-lossless) fallback.

Jobs live in the ``downloads`` table keyed by ``(source_id, source)``. Files land
in the import inbox, so the existing importer tags and files them and the next
sync slots them into playlists. Provider order and enable flags are configurable;
each provider has its own pause keys, and Tidal is paced to one download at a
time with a minimum gap and an hourly soft cap.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import sys
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select

from metaphora.acquire.resolve_store import record_from_outcome, upsert_record
from metaphora.acquire.tidal import (
    TIDAL_QUALITIES,
    TidalError,
    TidalFetcher,
    TidalRateLimited,
    TidalUnauthorized,
)
from metaphora.config import Settings
from metaphora.db.engine import Database
from metaphora.db.tables import Download, Track, utcnow

log = logging.getLogger(__name__)

QUALITIES = ("best", "flac", "ogg320", "ogg160", "aac")
BIN_NAME = "spotify-lossless"
PROVIDERS = ("tidal", "spotify")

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

REFUSED_STATUSES = frozenset({"no_flac", "not_found", "no_match"})
LibraryCheck = Callable[[Track], Awaitable[bool]]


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
        self._tasks: list[asyncio.Task[None]] = []
        self._waking = asyncio.Event()
        self._stop = asyncio.Event()
        self._claim_lock = asyncio.Lock()
        self._claimed_files: set[str] = set()
        self._tidal_busy = False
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

    async def source_order(self) -> list[str]:
        from metaphora.db.engine import DbKeyValueStore

        store = DbKeyValueStore(self.db, prefix="dl:")
        stored = await store.get("sources")
        if stored is not None:
            order: list[str] = []
            for raw in stored.split(","):
                name = raw.strip().lower()
                if name in PROVIDERS and name not in order:
                    order.append(name)
            if order:
                return order
        configured = self.settings.download_source_order
        return configured or ["tidal", "spotify"]

    async def set_source_order(self, sources: list[str]) -> None:
        from metaphora.db.engine import DbKeyValueStore

        clean: list[str] = []
        for name in sources:
            name = name.strip().lower()
            if name in PROVIDERS and name not in clean:
                clean.append(name)
        if not clean:
            raise ValueError("Pick at least one download source")
        await DbKeyValueStore(self.db, prefix="dl:").set("sources", ",".join(clean))

    async def tidal_enabled(self) -> bool:
        from metaphora.db.engine import DbKeyValueStore

        stored = await DbKeyValueStore(self.db, prefix="dl:").get("tidal_enabled")
        if stored is None:
            return self.settings.tidal_enabled
        return stored == "1"

    async def set_tidal_enabled(self, on: bool) -> None:
        from metaphora.db.engine import DbKeyValueStore

        await DbKeyValueStore(self.db, prefix="dl:").set("tidal_enabled", "1" if on else "0")

    async def spotify_enabled(self) -> bool:
        from metaphora.db.engine import DbKeyValueStore

        stored = await DbKeyValueStore(self.db, prefix="dl:").get("spotify_enabled")
        if stored is None:
            return self.settings.spotify_download_enabled
        return stored == "1"

    async def set_spotify_enabled(self, on: bool) -> None:
        from metaphora.db.engine import DbKeyValueStore

        await DbKeyValueStore(self.db, prefix="dl:").set("spotify_enabled", "1" if on else "0")

    async def tidal_quality(self) -> str:
        from metaphora.db.engine import DbKeyValueStore

        stored = await DbKeyValueStore(self.db, prefix="dl:").get("tidal_quality")
        return stored if stored in TIDAL_QUALITIES else self.settings.tidal_quality

    async def set_tidal_quality(self, quality: str) -> None:
        from metaphora.db.engine import DbKeyValueStore

        if quality not in TIDAL_QUALITIES:
            raise ValueError("Tidal quality must be high or max")
        await DbKeyValueStore(self.db, prefix="dl:").set("tidal_quality", quality)

    async def eligible_sources(self) -> list[str]:
        """Providers that may be used right now, in configured order."""
        out: list[str] = []
        for source in await self.source_order():
            if source == "tidal":
                if (
                    await self.tidal_enabled()
                    and self.tidal is not None
                    and self.tidal.configured()
                    and await self.paused_until("tidal") is None
                ):
                    out.append(source)
            elif source == "spotify" and (
                await self.spotify_enabled() and await self.paused_until("spotify") is None
            ):
                out.append(source)
        return out

    # -- lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        if not self.enabled:
            return
        self._stop.clear()
        self._tidal_busy = False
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
    ) -> int:
        """Queue tracks for download. Returns how many tracks were newly queued."""
        qualities = QUALITIES + TIDAL_QUALITIES
        explicit = quality if quality in qualities else None
        spotify_quality = explicit if explicit in QUALITIES else await self.current_quality()
        tidal_quality = explicit if explicit in TIDAL_QUALITIES else await self.tidal_quality()
        eligible = await self.eligible_sources()
        added = 0
        async with self.db.session() as s:
            rows = (
                (await s.execute(select(Track).where(Track.source_id.in_(track_ids))))
                .scalars()
                .all()
            )
            for t in rows:
                if limit is not None and added >= limit:
                    break
                if not t.url:
                    continue
                existing = list(
                    (
                        await s.scalars(
                            select(Download)
                            .where(Download.source_id == t.source_id)
                            .order_by(Download.updated_at.desc())
                        )
                    ).all()
                )
                if any(r.status in ("queued", "running", "done") for r in existing):
                    # One track, one job: already active or already downloaded somewhere.
                    continue
                if t.target_id is not None:
                    # Already matched in the library (any source).
                    continue
                if retry and existing:
                    candidate = existing[0]
                    if candidate.status in ("failed", *REFUSED_STATUSES) and (
                        candidate.source in PROVIDERS
                    ):
                        await self._reset_row(
                            candidate, t, candidate.source, spotify_quality, tidal_quality
                        )
                        added += 1
                        continue
                if self.library_has is not None:
                    try:
                        if await self.library_has(t):
                            continue
                    except Exception:
                        log.warning("Library check failed; queueing %s anyway", t.title)
                by_source = {r.source: r for r in existing}
                for source in eligible:
                    row = by_source.get(source)
                    if row is not None and row.status in ("not_found", "no_match"):
                        continue  # provider had no match: try the next enabled one
                    if row is not None and row.status == "no_flac":
                        if source == "spotify" and spotify_quality != "flac":
                            pass  # an explicit non-FLAC quality can still retry Spotify
                        else:
                            continue
                    if row is not None:
                        await self._reset_row(row, t, source, spotify_quality, tidal_quality)
                    else:
                        q = tidal_quality if source == "tidal" else spotify_quality
                        s.add(
                            Download(
                                source_id=t.source_id,
                                source=source,
                                url=t.url,
                                title=t.title,
                                artists=list(t.artists or []),
                                quality=q,
                            )
                        )
                    added += 1
                    break
        if added:
            self.wake()
        return added

    async def _reset_row(
        self,
        row: Download,
        track: Track,
        source: str,
        spotify_quality: str,
        tidal_quality: str,
    ) -> None:
        row.status, row.error = "queued", ""
        row.quality = tidal_quality if source == "tidal" else spotify_quality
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
        """Queue every track that is not in the library yet (auto-download)."""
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

    async def enqueue_fallback(self, track_id: str, after_source: str) -> bool:
        """After a provider refuses, queue the next enabled provider for the track."""
        order = await self.source_order()
        eligible = await self.eligible_sources()
        if after_source not in order:
            return False
        later = order[order.index(after_source) + 1 :]
        candidates = [s for s in later if s in eligible]
        if not candidates:
            return False
        source = candidates[0]
        spotify_quality = await self.current_quality()
        tidal_quality = await self.tidal_quality()
        created = False
        async with self.db.session() as s:
            track = await s.get(Track, track_id)
            if track is None or track.target_id is not None:
                return False
            existing = list(
                (await s.scalars(select(Download).where(Download.source_id == track_id))).all()
            )
            if any(r.status in ("queued", "running", "done") for r in existing):
                return False
            current = next((r for r in existing if r.source == source), None)
            quality = tidal_quality if source == "tidal" else spotify_quality
            if current is None:
                s.add(
                    Download(
                        source_id=track.source_id,
                        source=source,
                        url=track.url or "",
                        title=track.title,
                        artists=list(track.artists or []),
                        quality=quality,
                    )
                )
                created = True
            elif current.status == "failed":
                await self._reset_row(current, track, source, spotify_quality, tidal_quality)
                created = True
        if created:
            self.wake()
        return created

    # -- pause state (per provider) ---------------------------------------------

    async def paused_until(self, source: str = "spotify") -> datetime | None:
        """When this provider's downloads resume, if it is paused."""
        from metaphora.db.engine import DbKeyValueStore

        store = DbKeyValueStore(self.db, prefix="dl:")
        keys = [f"{source}:paused_until"]
        if source == "spotify":
            keys.append("paused_until")  # legacy global pause key
        now = datetime.now(UTC)
        latest: datetime | None = None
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
            if until > now and (latest is None or until > latest):
                latest = until
        return latest

    async def _pause(self, source: str = "spotify") -> datetime:
        """Back off after a throttle: 15 min first, doubling on repeats (max 6 h)."""
        from metaphora.db.engine import DbKeyValueStore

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
        await DbKeyValueStore(self.db, prefix="dl:").set(
            f"{source}:paused_until", until.isoformat()
        )
        return until

    async def resume(self, source: str) -> None:
        """Clear a pause (auto or manual) for one provider."""
        from metaphora.db.engine import DbKeyValueStore

        if source not in PROVIDERS:
            raise ValueError("Unknown download source")
        store = DbKeyValueStore(self.db, prefix="dl:")
        await store.set(f"{source}:paused_until", None)
        await store.set(f"{source}:pause_streak", None)
        if source == "spotify":
            await store.set("paused_until", None)
            await store.set("pause_streak", None)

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

        await DbKeyValueStore(self.db, prefix="dl:").set("auto", "1" if on else "0")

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
                    self._tidal_busy = False
            gap = self.settings.download_gap_seconds
            if gap > 0:
                await asyncio.sleep(gap)

    async def _next_job(self) -> Download | None:
        async with self._claim_lock:
            eligible = await self.eligible_sources()
            if not eligible:
                return None
            async with self.db.session() as s:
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
                for row in rows:
                    source = row.source or "spotify"
                    if source not in eligible:
                        continue
                    if source == "tidal":
                        if self._tidal_busy or not self._tidal_gap_elapsed(now):
                            continue
                        if await self.tidal_cap_reached():
                            continue
                        self._tidal_busy = True
                        self._last_tidal_started = now
                    row.status, row.updated_at, row.started_at = "running", now, now
                    row.bytes_done, row.bytes_total_est, row.bitrate = 0, None, None
                    return row
            return None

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
            await self._finish(job, "failed", error=f"{exc.__class__.__name__}: {exc}")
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
            await self._finish(
                job, "failed", error=f"timed out after {self.settings.download_timeout}s"
            )
            return
        if proc.returncode != 0:
            detail = str(lines[-1])[:500] if lines else f"exit {proc.returncode}"
            if is_no_flac_error(job.quality, detail) or (
                job.quality == "flac" and any(is_no_flac_error(job.quality, line) for line in lines)
            ):
                await self._finish(
                    job,
                    "no_flac",
                    error="No FLAC on Spotify (only lower quality is offered)",
                )
                await self.enqueue_fallback(job.source_id, "spotify")
                return
            if any(is_rate_limit_error(line) for line in [detail, *lines]):
                until = await self._pause("spotify")
                log.warning(
                    "Spotify is throttling downloads; pausing the queue until %s",
                    until.astimezone().strftime("%H:%M"),
                )
                await self._requeue(job, "Paused: Spotify is throttling downloads; will retry.")
                return
            await self._finish(job, "failed", error=detail)
            return
        newest = self._find_output(job)
        if newest is None:
            await self._finish(job, "failed", error="binary finished but produced no file")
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
            await self._finish(job, "failed", error="Track no longer exists")
            return
        if self.library_has is not None:
            try:
                if await self.library_has(track):
                    await self._finish(job, "skipped", error="Already in the library")
                    return
            except Exception:
                log.warning("Library check failed before Tidal download; continuing")
        try:
            outcome = await tidal.resolve(track)
        except TidalRateLimited as exc:
            until = await self._pause("tidal")
            log.warning(
                "Tidal is rate limiting; pausing Tidal until %s (%s)",
                until.astimezone().strftime("%H:%M"),
                exc,
            )
            await self._requeue(job, "Paused: Tidal is rate limiting downloads; will retry.")
            return
        except TidalUnauthorized as exc:
            until = await self._pause("tidal")
            log.warning(
                "Tidal authorization problem; pausing Tidal until %s (%s)",
                until.astimezone().strftime("%H:%M"),
                exc,
            )
            await self._requeue(
                job, "Paused: Tidal session needs attention — run tiddl auth login."
            )
            return
        except TidalError as exc:
            await self._finish(job, "failed", error=str(exc)[:500])
            return

        record = record_from_outcome(track.source_id, outcome)
        if record is not None:
            await upsert_record(self.db, record)

        if outcome.status == "already_in_library":
            await self._finish(job, "skipped", error=outcome.reason or "Already in the library")
            return
        if outcome.status in ("not_found", "no_match"):
            await self._finish(job, outcome.status, error=f"Tidal: {outcome.reason}"[:500])
            await self.enqueue_fallback(job.source_id, "tidal")
            return
        match = outcome.match
        if match is None:
            await self._finish(job, "failed", error="Tidal resolved without a track")
            return

        duplicate = await self._other_tidal_row(job, match.provider_id)
        if duplicate is not None:
            await self._finish(
                job, "skipped", error=f"Same Tidal track as {duplicate} ({match.provider_id})"
            )
            return

        await self._update_match(
            job,
            provider_id=match.provider_id,
            matched_by=match.method,
            score=match.score,
            label=match.label,
        )
        quality = job.quality if job.quality in TIDAL_QUALITIES else await self.tidal_quality()
        staging = self._staging_dir(job)

        async def on_progress(done: int, total: int | None, bitrate: int | None) -> None:
            await self._update_progress(
                job.source_id, source=job.source, done=done, total=total, bitrate=bitrate
            )

        try:
            result = await tidal.download(track, match, quality, staging, on_progress)
        except Exception as exc:
            shutil.rmtree(staging, ignore_errors=True)
            await self._finish(job, "failed", error=f"{exc.__class__.__name__}: {exc}")
            return
        if result.status == "done" and result.path is not None:
            dest = self._move_to_inbox(result.path)
            shutil.rmtree(staging, ignore_errors=True)
            if dest is None:
                await self._finish(job, "failed", error="could not move the file into the inbox")
                return
            note = f"ISRC {result.got_isrc or 'none'}"
            if result.expected_isrc:
                note += f" (expected {result.expected_isrc})"
            size = dest.stat().st_size
            await self._finish(job, "done", error=note[:500], file_name=dest.name, bytes_done=size)
            return
        shutil.rmtree(staging, ignore_errors=True)
        if result.status == "no_flac":
            await self._finish(job, "no_flac", error="No FLAC on Tidal (only AAC is offered)")
            await self.enqueue_fallback(job.source_id, "tidal")
            return
        if result.status == "not_found":
            await self._finish(job, "not_found", error=f"Tidal: {result.reason}"[:500])
            await self.enqueue_fallback(job.source_id, "tidal")
            return
        if result.status == "no_match":
            await self._finish(job, "no_match", error=f"Tidal: {result.reason}"[:500])
            await self.enqueue_fallback(job.source_id, "tidal")
            return
        if result.status == "rate_limited":
            until = await self._pause("tidal")
            log.warning(
                "Tidal is rate limiting downloads; pausing Tidal until %s (%s)",
                until.astimezone().strftime("%H:%M"),
                result.reason,
            )
            await self._requeue(job, "Paused: Tidal is rate limiting downloads; will retry.")
            return
        if result.status == "auth_error":
            until = await self._pause("tidal")
            log.warning(
                "Tidal session problem; pausing Tidal until %s (%s)",
                until.astimezone().strftime("%H:%M"),
                result.reason,
            )
            await self._requeue(
                job, "Paused: Tidal session needs attention — run tiddl auth login."
            )
            return
        await self._finish(job, "failed", error=(result.reason or "Tidal download failed")[:500])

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

    async def _requeue(self, job: Download, note: str) -> None:
        async with self.db.session() as s:
            row = await s.get(Download, (job.source_id, job.source))
            if row is None:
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
        if status == "done":
            from metaphora.db.engine import DbKeyValueStore

            store = DbKeyValueStore(self.db, prefix="dl:")
            source = job.source or "spotify"
            await store.set(f"{source}:pause_streak", None)
            if source == "spotify":
                await store.set("pause_streak", None)
        log.info("Download %s [%s]: %s %s", job.title, job.source, status, error or file_name or "")
