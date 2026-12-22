"""Spotify downloads via the bundled spotify-lossless binary.

Tracks are downloaded at the selected quality tier (best/flac/ogg320/ogg160/aac)
into the import inbox, so the existing inbox importer tags them, files them into
the library, and the next sync slots them into their playlists. One download at
a time; jobs survive restarts because they live in the ``downloads`` table.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select

from metaphora.config import Settings
from metaphora.db.engine import Database
from metaphora.db.tables import Download, Track, utcnow

log = logging.getLogger(__name__)

QUALITIES = ("best", "flac", "ogg320", "ogg160", "aac")
BIN_NAME = "spotify-lossless"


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


class Downloader:
    MAX_WORKERS = 3

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self._tasks: list[asyncio.Task[None]] = []
        self._waking = asyncio.Event()
        self._stop = asyncio.Event()
        self._claim_lock = asyncio.Lock()
        self._claimed_files: set[str] = set()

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

    # -- lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        if not self.enabled:
            return
        self._stop.clear()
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
    ) -> int:
        """Queue tracks for download. Returns how many were newly queued."""
        if quality not in QUALITIES:
            quality = await self.current_quality()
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
                existing = await s.get(Download, t.source_id)
                if existing is not None and existing.status in ("queued", "running", "done"):
                    continue
                if existing is not None and existing.status == "no_flac" and quality == "flac":
                    continue
                if existing is None:
                    s.add(
                        Download(
                            source_id=t.source_id,
                            url=t.url,
                            title=t.title,
                            artists=list(t.artists or []),
                            quality=quality,
                        )
                    )
                else:
                    existing.status, existing.error = "queued", ""
                    existing.quality, existing.updated_at = quality, utcnow()
                    existing.started_at = None
                    existing.bytes_done = existing.bytes_total_est = existing.bitrate = None
                added += 1
        if added:
            self.wake()
        return added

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

    DEFAULT_PAUSE = 15 * 60
    MAX_PAUSE = 6 * 3600

    async def paused_until(self) -> datetime | None:
        """When downloads resume, if Spotify is throttling the account's streaming requests."""
        from metaphora.db.engine import DbKeyValueStore

        raw = await DbKeyValueStore(self.db, prefix="dl:").get("paused_until")
        if not raw:
            return None
        try:
            until = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return until if until > datetime.now(UTC) else None

    async def _pause(self) -> datetime:
        """Back off after a throttle: 15 min the first time, doubling on repeats (max 6 h)."""
        from metaphora.db.engine import DbKeyValueStore

        store = DbKeyValueStore(self.db, prefix="dl:")
        current = await self.paused_until()
        if current is not None:
            return current  # several workers hit the same throttle together: one pause
        try:
            streak = int(await store.get("pause_streak") or 0)
        except ValueError:
            streak = 0
        seconds = min(self.DEFAULT_PAUSE * (2**streak), self.MAX_PAUSE)
        until = datetime.now(UTC) + timedelta(seconds=seconds)
        await store.set("paused_until", until.isoformat())
        await store.set("pause_streak", str(streak + 1))
        return until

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
            if await self.paused_until() is not None:
                await asyncio.sleep(5)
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
            gap = self.settings.download_gap_seconds
            if gap > 0:
                await asyncio.sleep(gap)

    async def _next_job(self) -> Download | None:
        async with self._claim_lock, self.db.session() as s:
            row = await s.scalar(
                select(Download)
                .where(Download.status == "queued")
                .order_by(Download.created_at)
                .limit(1)
            )
            if row is None:
                return None
            now = utcnow()
            row.status, row.updated_at, row.started_at = "running", now, now
            row.bytes_done, row.bytes_total_est, row.bitrate = 0, None, None
            return row

    async def _run_job(self, job: Download) -> None:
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
                    await self._update_progress(job.source_id, total=est, bitrate=bitrate)

        async def poll_part() -> None:
            while True:
                await asyncio.sleep(1.0)
                part = self._current_part()
                if part is not None:
                    try:
                        size = part.stat().st_size
                    except OSError:
                        continue
                    await self._update_progress(job.source_id, done=size)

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
                return
            if any(is_rate_limit_error(line) for line in [detail, *lines]):
                until = await self._pause()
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

    async def _duration_ms(self, source_id: str) -> int | None:
        async with self.db.session() as s:
            row = await s.get(Track, source_id)
            return row.duration_ms if row is not None else None

    async def _update_progress(
        self,
        source_id: str,
        *,
        done: int | None = None,
        total: int | None = None,
        bitrate: int | None = None,
    ) -> None:
        async with self.db.session() as s:
            row = await s.get(Download, source_id)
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

    def _newest_in_inbox(self) -> Path | None:
        assert self.settings.inbox_dir is not None
        files = [
            p
            for p in self.settings.inbox_dir.iterdir()
            if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".part")
        ]
        return max(files, key=lambda p: p.stat().st_mtime, default=None)

    def _find_output(self, job: Download) -> Path | None:
        """Pick the file this job produced, even when several workers finish together."""
        assert self.settings.inbox_dir is not None
        files = [
            p
            for p in self.settings.inbox_dir.iterdir()
            if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".part")
        ]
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
            row = await s.get(Download, job.source_id)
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
            row = await s.get(Download, job.source_id)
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

            await DbKeyValueStore(self.db, prefix="dl:").set("pause_streak", None)
        log.info("Download %s: %s %s", job.title, status, error or file_name or "")
