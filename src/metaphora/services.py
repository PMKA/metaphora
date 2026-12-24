"""Wires settings, database, plugins and background jobs together."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy import func, select

from metaphora.acquire.download import Downloader
from metaphora.acquire.inbox import InboxImporter
from metaphora.acquire.lidarr import LidarrClient
from metaphora.acquire.resolve_store import ResolveRunner
from metaphora.acquire.tags import FileTags
from metaphora.acquire.tidal import TidalFetcher, TidalTrack
from metaphora.config import Settings
from metaphora.core.auth import AuthService
from metaphora.core.http import new_client
from metaphora.core.matching import MatcherConfig, artist_keys, clean_title
from metaphora.core.plugins import PluginContext, Source, Target, load_source, load_target
from metaphora.core.schedule import Scheduler
from metaphora.core.settings_store import SettingsStore, env_defaults
from metaphora.core.sync import AlreadyRunning, SyncEngine
from metaphora.db.engine import Database, DbKeyValueStore, migrate
from metaphora.db.tables import Playlist, PlaylistTrack, Run, Track, utcnow
from metaphora.security import SecretBox, resolve_secret_key
from metaphora.targets.navidrome.client import SubsonicClient

log = logging.getLogger(__name__)

DEDUP_PAGE_SIZE = 50
DEDUP_SEARCH_PAGES = 3


def _song_isrcs(song: dict[str, Any]) -> set[str]:
    """Navidrome sends `isrc` as a list (OpenSubsonic); older servers send a string."""
    raw = song.get("isrc")
    items = raw if isinstance(raw, list) else [raw]
    return {str(i).strip().upper() for i in items if i}


def _same_recording(song: dict[str, Any], tags: FileTags, keys: frozenset[str]) -> bool:
    """A library song is this recording: same ISRC, or same title, artist and album.

    Titles keep version words (live, remix...), so a live cut or a cover by someone
    else never claims the studio recording.
    """
    wanted = (tags.isrc or "").strip().upper()
    have = _song_isrcs(song)
    if wanted and have:
        # Both sides name a recording: a different ISRC is a different recording
        # (a remaster or re-recording), whatever the titles say.
        return wanted in have
    return (
        clean_title(song.get("title") or "") == clean_title(tags.title)
        and bool(artist_keys([song.get("artist") or ""]) & keys)
        and clean_title(song.get("album") or "") == clean_title(tags.album)
    )


class Services:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.db: Database
        self.http: httpx.AsyncClient
        self.auth: AuthService
        self.settings_store: SettingsStore
        self.secret_key_source = "file"
        self._env_defaults: dict[str, str] = {}
        self.source: Source | None = None
        self.target: Target | None = None
        self.engine: SyncEngine | None = None
        self.importer: InboxImporter | None = None
        self.downloader: Downloader | None = None
        self.tidal: TidalFetcher | None = None
        self.resolve_runner: ResolveRunner | None = None
        self.lidarr: LidarrClient | None = None
        self.scheduler: Scheduler | None = None
        self._tasks: list[asyncio.Task[None]] = []
        self._import_sync_pending = False

    async def start(self) -> None:
        s = self.settings
        await asyncio.to_thread(migrate, s.db_path)
        self.db = Database(s.db_path)
        await self._fail_interrupted_runs()
        self.http = new_client()
        self._env_defaults = env_defaults(s)
        key_text, self.secret_key_source = resolve_secret_key(
            s.secret_key.get_secret_value() if s.secret_key else None, s.data_dir
        )
        box = SecretBox(key_text)
        self.settings_store = SettingsStore(self.db, box, self._env_defaults)
        await self.settings_store.apply(s)
        self.auth = AuthService(self.db, box)
        await self.auth.ensure_setup_token()
        self._load_plugins()
        self.scheduler = Scheduler(
            DbKeyValueStore(self.db, prefix="app:"),
            s.default_schedule(),
            self._scheduled_sync,
            self._last_started,
        )
        await self.scheduler.load()
        self._tasks.append(asyncio.create_task(self.scheduler.run_forever(), name="scheduler"))
        if s.sync_on_start:
            self._tasks.append(asyncio.create_task(self._startup_sync(), name="startup-sync"))
        elif self.engine is not None:
            # Files filed while the app was down or rate-limited should show as in-library
            # without asking Spotify for anything.
            self._tasks.append(asyncio.create_task(self._startup_rematch(), name="startup-rematch"))
        self.tidal = TidalFetcher(s)
        self.resolve_runner = ResolveRunner(self.db, self.tidal)
        if s.import_enabled:
            assert s.inbox_dir and s.library_dir
            dedup = self._navidrome_dedup()
            self.importer = InboxImporter(
                self.db,
                s.inbox_dir,
                s.library_dir,
                subdir=s.import_subdir,
                settle_seconds=s.import_settle_seconds,
                delete_duplicates=s.import_delete_duplicates,
                after_import=self._after_import,
                layout=s.import_layout,
                multidisc=s.import_multidisc,
                dedup=dedup,
            )
            self._tasks.append(asyncio.create_task(self.importer.run(), name="inbox"))
        if s.lidarr_enabled:
            assert s.lidarr_url and s.lidarr_api_key and s.lidarr_root_folder
            self.lidarr = LidarrClient(
                self.http,
                s.lidarr_url,
                s.lidarr_api_key.get_secret_value(),
                s.lidarr_root_folder,
                s.lidarr_quality_profile_id,
                s.lidarr_metadata_profile_id,
            )
        if s.download_enabled and s.inbox_dir is not None:
            library_has = self._build_library_check()
            self.downloader = Downloader(self.db, s, tidal=self.tidal, library_has=library_has)
            if library_has is not None:
                self.tidal.resolver.library_has = library_has
            await self.downloader.start()

    async def _fail_interrupted_runs(self) -> None:
        """A run left 'running' by a previous process was interrupted; record that honestly."""
        await self.mark_orphaned_runs("interrupted by restart")

    async def mark_orphaned_runs(self, reason: str) -> int:
        """Record runs stuck at 'running' as failed when no sync task is active.

        A sync task can die before it writes its outcome (for example an
        ``OperationalError: database is locked`` in the final write), which used to
        leave the run row 'running' until the next restart.
        """
        if self.engine is not None and self.engine.running:
            return 0
        async with self.db.session() as s:
            rows = list((await s.scalars(select(Run).where(Run.status == "running"))).all())
            for row in rows:
                row.status = "failed"
                row.error = reason
                row.finished_at = utcnow()
        if rows:
            log.warning("Marked %d orphaned sync run(s) as failed (%s).", len(rows), reason)
        return len(rows)

    def _load_plugins(self) -> None:
        s = self.settings
        ctx = PluginContext(s, self.http, DbKeyValueStore(self.db, prefix="plugin:"))
        self.source = load_source(ctx)
        self.target = load_target(ctx)
        if self.source is None:
            log.warning("Source %r is not configured.", s.source)
        if self.target is None:
            log.warning("Target %r is not configured.", s.target)
        if self.source and self.target:
            self.engine = SyncEngine(
                self.db,
                self.source,
                self.target,
                playlist_prefix=s.navidrome_playlist_prefix,
                matcher_config=MatcherConfig(fuzzy_min_score=s.fuzzy_min_score),
            )
        else:
            self.engine = None
        if self.importer is not None:
            self.importer.dedup = self._navidrome_dedup()

    async def reload_settings(self) -> None:
        """Re-apply DB overrides over env defaults and reload plugins without a restart."""
        await self.settings_store.apply(self.settings)
        self._load_plugins()
        if self.importer is not None:
            s = self.settings
            self.importer.layout = s.import_layout
            self.importer.multidisc = s.import_multidisc
            self.importer.subdir = s.import_subdir
        if self.downloader is not None:
            library_has = self._build_library_check()
            self.downloader.library_has = library_has
            if self.tidal is not None:
                self.tidal.resolver.library_has = library_has

    async def stop(self) -> None:
        if self.importer:
            self.importer.stop()
        if self.downloader:
            await self.downloader.stop()
        if self.resolve_runner:
            await self.resolve_runner.stop()
        if self.tidal:
            await self.tidal.close()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        await self.http.aclose()
        await self.db.close()

    async def run_sync(
        self, trigger: str, only: set[str] | None = None, offline: bool = False
    ) -> int | None:
        """Run a sync. ``offline`` matches the stored playlists against the library without
        asking the source (Spotify) for anything, so it works while rate-limited."""
        if self.engine is None:
            return None
        if self.source and not offline and not (await self.source.status()).ready:
            log.info("Skipping %s sync: %s is not connected.", trigger, self.source.name)
            return None
        # A task that died before finishing leaves its run row 'running'; clean it up.
        await self.mark_orphaned_runs("task ended without finishing")
        try:
            result = await self.engine.run(trigger, only, offline)
        except AlreadyRunning:
            return None
        except Exception as exc:
            # The final write can fail (e.g. a transient 'database is locked') and leave
            # the run row 'running'; record the failure rather than leaving it stuck.
            try:
                await self.mark_orphaned_runs(
                    f"{exc.__class__.__name__}: sync task ended without recording its result"
                )
            except Exception:
                log.warning("Could not mark the interrupted sync run failed", exc_info=True)
            raise
        if (
            not offline
            and trigger in ("schedule", "startup", "manual")
            and self.downloader is not None
            and await self.downloader.auto_enabled()
        ):
            result_auto = await self.downloader.auto_fetch()
            queued = int(result_auto.get("queued", 0))
            album_tracks = int(result_auto.get("album_tracks", 0))
            if queued or album_tracks:
                log.info(
                    "Auto-fetch queued %d new track(s)%s.",
                    queued,
                    f" + {album_tracks} album track(s)" if album_tracks else "",
                )
        return result

    def _build_library_check(self) -> Callable[[Track], Awaitable[bool]] | None:
        dedup = self._navidrome_dedup()
        if dedup is None:
            return None

        async def check(track: Track) -> bool:
            artists = [str(a) for a in (track.artists or []) if a]
            tags = FileTags(
                title=track.title,
                artist=", ".join(artists),
                album_artist=track.album_artist or (artists[0] if artists else ""),
                album=track.album or "",
                isrc=track.isrc,
            )
            return await dedup(tags)

        return check

    def album_presence_check(self) -> Callable[[TidalTrack, str, str], Awaitable[bool]]:
        """True when a Tidal album track is already in the Navidrome library."""
        dedup = self._navidrome_dedup()
        if dedup is None:

            async def never(tt: TidalTrack, album_title: str, album_artist: str) -> bool:
                return False

            return never

        async def check(tt: TidalTrack, album_title: str, album_artist: str) -> bool:
            artists = [str(a) for a in (tt.artists or []) if a] or (
                [album_artist] if album_artist else []
            )
            tags = FileTags(
                title=tt.title,
                artist=", ".join(artists),
                album_artist=tt.album_artist or album_artist or (artists[0] if artists else ""),
                album=tt.album or album_title,
                isrc=tt.isrc,
            )
            try:
                return await dedup(tags)
            except Exception:
                return False

        return check

    async def album_in_library(self, title: str, artist: str) -> bool:
        """True when Navidrome has an album by this name and artist (maybe incomplete)."""
        nd = self._navidrome_client()
        if nd is None:
            return False
        keys = artist_keys([artist])
        for page in range(DEDUP_SEARCH_PAGES):
            try:
                body = await nd.call(
                    "search3",
                    {
                        "query": title,
                        "albumCount": DEDUP_PAGE_SIZE,
                        "albumOffset": page * DEDUP_PAGE_SIZE,
                        "songCount": 0,
                    },
                )
            except Exception:
                return False
            albums = body.get("searchResult3", {}).get("album", [])
            if any(
                clean_title(album.get("name") or "") == clean_title(title)
                and bool(artist_keys([album.get("artist") or ""]) & keys)
                for album in albums
            ):
                return True
            if not albums:
                break
        return False

    def _navidrome_client(self) -> SubsonicClient | None:
        s = self.settings
        if not (
            s.import_nd_dedup and s.navidrome_url and s.navidrome_user and s.navidrome_password
        ):
            return None
        return SubsonicClient(
            self.http, s.navidrome_url, s.navidrome_user, s.navidrome_password.get_secret_value()
        )

    def _navidrome_dedup(self) -> Callable[[FileTags], Awaitable[bool]] | None:
        """Check the Navidrome library before filing: ISRC first, then title+artist+album."""
        nd = self._navidrome_client()
        if nd is None:
            return None

        async def dedup(tags: FileTags) -> bool:
            keys = artist_keys([tags.artist, tags.album_artist])
            for page in range(DEDUP_SEARCH_PAGES):
                try:
                    body = await nd.call(
                        "search3",
                        {
                            "query": tags.title,
                            "songCount": DEDUP_PAGE_SIZE,
                            "songOffset": page * DEDUP_PAGE_SIZE,
                        },
                    )
                except Exception:
                    log.warning("Navidrome dedup check failed; filing %s anyway", tags.title)
                    return False
                songs = body.get("searchResult3", {}).get("song", [])
                if any(_same_recording(song, tags, keys) for song in songs):
                    return True
                if not songs:
                    break
            return False

        return dedup

    async def _last_started(self) -> datetime | None:
        async with self.db.session() as s:
            value: datetime | None = await s.scalar(select(func.max(Run.started_at)))
        return value

    async def _scheduled_sync(self) -> None:
        await self.run_sync("schedule")

    async def _startup_sync(self) -> None:
        await self.run_sync("startup")

    async def _startup_rematch(self) -> None:
        await asyncio.sleep(5)
        await self.run_sync("rematch", offline=True)

    async def _after_import(self, count: int, track_ids: list[str] | None = None) -> None:
        """New files landed: rescan the library, then re-match the playlists they belong to."""
        if self.target is None or self._import_sync_pending:
            return
        self._import_sync_pending = True
        try:
            await self.target.start_scan()
            await asyncio.sleep(2)
            for _ in range(360):
                if not await self.target.scanning():
                    break
                await asyncio.sleep(5)
            for _ in range(120):
                if self.engine is None or not self.engine.running:
                    break
                await asyncio.sleep(10)
            affected: set[str] = set()
            if track_ids:
                async with self.db.session() as s:
                    rows = await s.scalars(
                        select(PlaylistTrack.playlist_id)
                        .join(Playlist, Playlist.source_id == PlaylistTrack.playlist_id)
                        .where(
                            PlaylistTrack.track_id.in_(track_ids),
                            Playlist.enabled.is_(True),
                            Playlist.present.is_(True),
                        )
                        .distinct()
                    )
                    affected = set(rows.all())
            if affected:
                log.info(
                    "%d new file(s) imported; matching again (%d playlist(s)).",
                    count,
                    len(affected),
                )
            else:
                log.info("%d new file(s) imported; matching again.", count)
            await self.run_sync("import", affected or None, offline=True)
        except Exception:
            log.exception("Rescan after import failed")
        finally:
            self._import_sync_pending = False
