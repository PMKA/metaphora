"""The sync engine: read playlists from the source, match their tracks against the
target library, and write the same playlists, in the same order, to the target.

Every run is idempotent. The source-to-target playlist id map lives in the
``playlists`` table, so a second run updates the playlist it made the first time
instead of making another one. A playlist deleted in the target is recreated.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import OperationalError

from metaphora.core.matching import LibraryIndex, Matcher, MatcherConfig
from metaphora.core.models import (
    LibraryTrack,
    MatchMethod,
    MatchResult,
    SourcePlaylist,
    SourcePlaylistSummary,
    SourceTrack,
)
from metaphora.core.plugins import Source, Target
from metaphora.db.engine import Database, DbKeyValueStore
from metaphora.db.tables import Override, Playlist, PlaylistTrack, Run, Track, utcnow

log = logging.getLogger(__name__)
_TAGS = re.compile(r"<[^>]+>")
MARKER = "by Metaphora."
FOOTER = "Synced from {source} " + MARKER


class AlreadyRunning(RuntimeError):
    pass


@dataclass(slots=True)
class RunLog:
    entries: list[dict[str, Any]] = field(default_factory=list)

    def add(self, level: str, message: str) -> None:
        getattr(log, level.lower(), log.info)(message)
        if len(self.entries) < 1000:
            self.entries.append(
                {
                    "at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "level": level,
                    "msg": message,
                }
            )


@dataclass(slots=True)
class Counters:
    playlists: int = 0
    tracks: int = 0
    matched: int = 0
    created: int = 0
    updated: int = 0
    covers: int = 0
    errors: int = 0
    reused: int = 0  # playlists matched from stored tracks instead of re-read from the source


DEFAULT_COOLDOWN = 30 * 60
MAX_COOLDOWN = 24 * 3600
# Recording a run's outcome must survive a brief 'database is locked': a sync that
# died of OperationalError must end up failed, never stuck at 'running'.
FINALIZE_RETRIES = 4
FINALIZE_RETRY_DELAY = 0.5


def comment_for(description: str, source_name: str) -> str:
    text = html.unescape(_TAGS.sub("", description or "")).strip()
    footer = FOOTER.format(source=source_name.capitalize())
    return f"{text}\n\n{footer}" if text else footer


def _url_key(url: str | None) -> str | None:
    return hashlib.sha256(url.encode()).hexdigest() if url else None


def _label(t: LibraryTrack) -> str:
    return f"{t.artist} - {t.title}" + (f" ({t.album})" if t.album else "")


class SyncEngine:
    def __init__(
        self,
        db: Database,
        source: Source,
        target: Target,
        *,
        playlist_prefix: str = "",
        matcher_config: MatcherConfig | None = None,
    ) -> None:
        self.db = db
        self.source = source
        self.target = target
        self.prefix = playlist_prefix
        self.matcher_config = matcher_config or MatcherConfig()
        self._lock = asyncio.Lock()
        self._guard = DbKeyValueStore(db, prefix="guard:")
        self.current_run: int | None = None
        self.progress: dict[str, Any] = {}

    @property
    def running(self) -> bool:
        return self._lock.locked()

    async def cooldown_until(self) -> datetime | None:
        """When the source's rate limit ends, if we are being throttled right now."""
        raw = await self._guard.get("cooldown_until")
        if not raw:
            return None
        try:
            until = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return until if until > datetime.now(UTC) else None

    async def _set_cooldown(self, retry_after: float | None) -> datetime:
        seconds = min(retry_after if retry_after else DEFAULT_COOLDOWN, MAX_COOLDOWN)
        until = datetime.now(UTC) + timedelta(seconds=seconds)
        await self._guard.set("cooldown_until", until.isoformat())
        return until

    async def run(
        self, trigger: str = "manual", only: set[str] | None = None, offline: bool = False
    ) -> int:
        if self._lock.locked():
            raise AlreadyRunning("A sync is already running.")
        async with self._lock:
            async with self.db.session() as s:
                run = Run(trigger=trigger)
                s.add(run)
                await s.flush()
                run_id = run.id
            self.current_run = run_id
            rlog, counts = RunLog(), Counters()
            status, error = "ok", None
            try:
                await self._run(rlog, counts, only, offline)
                if counts.errors:
                    status = "partial"
            except Exception as exc:
                log.exception("Sync failed")
                status, error = "failed", f"{exc.__class__.__name__}: {exc}"
                rlog.add("ERROR", f"Sync stopped: {error}")
            finally:
                self.current_run = None
                self.progress = {}
                await self._finalize_run(run_id, status, error, rlog, counts)
            return run_id

    async def _finalize_run(
        self,
        run_id: int,
        status: str,
        error: str | None,
        rlog: RunLog,
        counts: Counters,
    ) -> None:
        """Record the run's outcome, retrying while the database is briefly locked."""
        delay = FINALIZE_RETRY_DELAY
        for attempt in range(FINALIZE_RETRIES + 1):
            try:
                await self._write_run_result(run_id, status, error, rlog, counts)
                return
            except OperationalError:
                if attempt >= FINALIZE_RETRIES:
                    raise
                log.warning(
                    "Sync run %s could not be recorded yet (database busy); retrying in %.1fs",
                    run_id,
                    delay,
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 2.0)

    async def _write_run_result(
        self,
        run_id: int,
        status: str,
        error: str | None,
        rlog: RunLog,
        counts: Counters,
    ) -> None:
        async with self.db.session() as s:
            run_row = await s.get(Run, run_id)
            assert run_row is not None
            run_row.status, run_row.error, run_row.finished_at = status, error, utcnow()
            run_row.log = rlog.entries
            for k in (
                "playlists",
                "tracks",
                "matched",
                "created",
                "updated",
                "covers",
                "errors",
            ):
                setattr(run_row, k, getattr(counts, k))

    async def refresh_playlists(self) -> list[SourcePlaylistSummary]:
        """Fetch the source's playlist list and store it, without syncing.

        A playlist seen for the first time is tracked as before. With auto-follow on
        it is also flagged as auto-followed so the Auto panel can list it and offer
        an Unfollow; an existing playlist's followed state is never changed here.
        """
        summaries = await self.source.list_playlists()
        auto_follow = await DbKeyValueStore(self.db, prefix="dl:").get("auto_follow") == "1"
        seen = {p.source_id for p in summaries}
        async with self.db.session() as s:
            rows = {p.source_id: p for p in (await s.scalars(select(Playlist))).all()}
            for p in summaries:
                row = rows.get(p.source_id)
                if row is None:
                    row = Playlist(
                        source_id=p.source_id,
                        enabled=True,
                        status="new",
                        auto_followed=auto_follow,
                    )
                    s.add(row)
                row.name, row.description, row.owner = p.name, p.description, p.owner
                row.owned_by_user, row.url, row.image_url = p.owned_by_user, p.url, p.image_url
                row.present = True
                if row.status != "synced" or row.total == 0:
                    row.total = p.track_count
            extra: list[SourcePlaylistSummary] = []
            for sid, row in rows.items():
                if sid in seen:
                    continue
                if row.manual:
                    # Added by link: the account's list never mentions it, so it stays.
                    extra.append(self._summary_from_row(row))
                else:
                    row.present = False
        return [*summaries, *extra]

    async def add_playlist(self, ref: str) -> SourcePlaylistSummary:
        """Add (or refresh) one playlist from a pasted link and keep it across syncs.

        The same Spotify playlist id is never stored twice: pasting one that is already
        known updates its details and turns it back on. Nothing is read from or written to
        the target here; the playlist is synced like any other.
        """
        lookup = getattr(self.source, "lookup_playlist", None)
        if lookup is None:
            raise NotImplementedError(f"{self.source.name} cannot add a playlist by link.")
        summary: SourcePlaylistSummary = await lookup(ref)
        async with self.db.session() as s:
            row = await s.get(Playlist, summary.source_id)
            if row is None:
                row = Playlist(source_id=summary.source_id, status="new")
                s.add(row)
            row.name, row.description, row.owner = summary.name, summary.description, summary.owner
            row.owned_by_user, row.url, row.image_url = (
                summary.owned_by_user,
                summary.url,
                summary.image_url,
            )
            row.manual = row.enabled = row.present = True
            row.snapshot = summary.snapshot
            if row.status == "error":
                row.status, row.error = "new", None
            if row.status != "synced" or row.total == 0:
                row.total = summary.track_count
        return summary

    @staticmethod
    def _summary_from_row(row: Playlist) -> SourcePlaylistSummary:
        return SourcePlaylistSummary(
            source_id=row.source_id,
            name=row.name,
            description=row.description,
            owner=row.owner,
            owned_by_user=row.owned_by_user,
            track_count=row.total,
            snapshot=row.snapshot,
            image_url=row.image_url,
            url=row.url,
        )

    async def _stored_summaries(self, only: set[str]) -> list[SourcePlaylistSummary]:
        """Summaries for a targeted sync, straight from the DB (no full source list call)."""
        async with self.db.session() as s:
            rows = (await s.scalars(select(Playlist).where(Playlist.source_id.in_(only)))).all()
        found = {row.source_id: self._summary_from_row(row) for row in rows}
        if not only <= found.keys():
            return await self.refresh_playlists()
        return [found[sid] for sid in only if sid in found]

    async def _stored_playlists(self, only: set[str] | None) -> list[SourcePlaylistSummary]:
        """Playlists that have been synced before, from the DB only (no source requests)."""
        async with self.db.session() as s:
            q = select(Playlist).where(
                Playlist.present.is_(True), Playlist.last_synced_at.is_not(None)
            )
            if only is not None:
                q = q.where(Playlist.source_id.in_(only))
            rows = (await s.scalars(q)).all()
        return [self._summary_from_row(row) for row in rows]

    async def _stored_playlist(self, summary: SourcePlaylistSummary) -> SourcePlaylist:
        """Rebuild a playlist's ordered tracks from what the last sync stored."""
        async with self.db.session() as s:
            rows = (
                await s.execute(
                    select(Track)
                    .join(PlaylistTrack, PlaylistTrack.track_id == Track.source_id)
                    .where(PlaylistTrack.playlist_id == summary.source_id)
                    .order_by(PlaylistTrack.position)
                )
            ).scalars()
            tracks = [
                SourceTrack(
                    source_id=r.source_id,
                    title=r.title,
                    artists=tuple(str(a) for a in (r.artists or [])),
                    album=r.album,
                    duration_ms=r.duration_ms,
                    isrc=r.isrc,
                    track_number=r.track_number,
                    disc_number=r.disc_number,
                    url=r.url,
                    album_artist=r.album_artist or "",
                    album_date=r.album_date,
                    album_total=r.album_total,
                )
                for r in rows
            ]
            row = await s.get(Playlist, summary.source_id)
            skipped = row.skipped if row else 0
        return SourcePlaylist(summary, tracks, skipped)

    async def _run(
        self, rlog: RunLog, counts: Counters, only: set[str] | None, offline: bool = False
    ) -> None:
        until = None if offline else await self.cooldown_until()
        if until is not None:
            offline = True
            local = until.astimezone().strftime("%H:%M")
            rlog.add(
                "WARNING",
                f"{self.source.name.capitalize()} is rate-limiting requests until about {local}. "
                "Matching from stored playlists; nothing is read from it.",
            )
        if offline:
            summaries = await self._stored_playlists(only)
            rlog.add(
                "INFO",
                f"Re-matching {len(summaries)} stored playlist(s) against {self.target.name} "
                f"(no {self.source.name} requests).",
            )
        elif only is not None:
            summaries = await self._stored_summaries(only)
            rlog.add("INFO", f"Syncing {len(summaries)} selected playlist(s).")
        else:
            summaries = await self.refresh_playlists()
            rlog.add("INFO", f"Found {len(summaries)} playlists on {self.source.name}.")
        async with self.db.session() as s:
            enabled = {
                p.source_id
                for p in (await s.scalars(select(Playlist).where(Playlist.enabled.is_(True)))).all()
            }
            overrides = {o.source_id: o for o in (await s.scalars(select(Override))).all()}
        todo = [
            p for p in summaries if p.source_id in enabled and (only is None or p.source_id in only)
        ]
        if not todo:
            rlog.add("INFO", "No playlists selected for syncing.")
            return

        index = LibraryIndex([t async for t in self.target.library()])
        rlog.add("INFO", f"Indexed {len(index)} tracks in {self.target.name}.")
        if len(index) == 0:
            rlog.add("WARNING", "The library looks empty, so nothing can match yet.")
        matcher = Matcher(index, self.matcher_config)
        cache: dict[str, MatchResult] = {}
        # A full run compares each playlist's snapshot with the one we stored and skips the
        # re-read when it is unchanged; an explicit "sync this playlist" always re-reads.
        skip_unchanged = only is None

        for n, summary in enumerate(todo):
            self.progress = {"done": n, "total": len(todo), "current": summary.name}
            try:
                try:
                    await self._sync_one(
                        summary, matcher, index, overrides, cache, rlog, counts,
                        offline=offline, skip_unchanged=skip_unchanged,
                    )  # fmt: skip
                except Exception as exc:
                    if getattr(exc, "status", None) != 429:
                        raise
                    until = await self._set_cooldown(getattr(exc, "retry_after", None))
                    if offline:
                        raise
                    local = until.astimezone().strftime("%H:%M")
                    rlog.add(
                        "WARNING",
                        f"{self.source.name.capitalize()} rate limit hit; backing off until about "
                        f"{local}. Finishing this run from stored playlists.",
                    )
                    offline = True
                    await self._sync_one(
                        summary, matcher, index, overrides, cache, rlog, counts,
                        offline=True, skip_unchanged=False,
                    )  # fmt: skip
                counts.playlists += 1
            except Exception as exc:
                counts.errors += 1
                msg = f"{exc.__class__.__name__}: {exc}"
                rlog.add("ERROR", f"{summary.name}: {msg}")
                log.debug("Playlist failed", exc_info=True)
                async with self.db.session() as s:
                    row = await s.get(Playlist, summary.source_id)
                    if row:
                        row.status, row.error = "error", msg
        if counts.reused:
            rlog.add(
                "INFO",
                f"{counts.reused} playlist(s) were matched from stored tracks "
                f"(unchanged on {self.source.name} or rate-limited).",
            )

    def _resolve(
        self,
        track: SourceTrack,
        matcher: Matcher,
        index: LibraryIndex,
        overrides: dict[str, Override],
    ) -> MatchResult:
        o = overrides.get(track.source_id)
        if o is not None:
            if o.ignored:
                return MatchResult(track, MatchMethod.NONE, reason="ignored")
            if o.target_id and (lib := index.get(o.target_id)):
                return MatchResult(track, MatchMethod.OVERRIDE, lib, 100.0)
        return matcher.match(track)

    async def _sync_one(
        self,
        summary: SourcePlaylistSummary,
        matcher: Matcher,
        index: LibraryIndex,
        overrides: dict[str, Override],
        cache: dict[str, MatchResult],
        rlog: RunLog,
        counts: Counters,
        *,
        offline: bool = False,
        skip_unchanged: bool = False,
    ) -> None:
        async with self.db.session() as s:
            prev = await s.get(Playlist, summary.source_id)
            use_stored = prev is not None and prev.last_synced_at is not None
            unchanged = (
                skip_unchanged
                and use_stored
                and prev is not None
                and bool(summary.snapshot)
                and summary.snapshot == prev.snapshot
            )
        if offline and not use_stored:
            return  # never synced, so there is nothing stored to match from
        if offline or unchanged:
            playlist = await self._stored_playlist(summary)
            counts.reused += 1
        else:
            playlist = await self.source.get_playlist(summary)
        results: list[MatchResult] = []
        for t in playlist.tracks:
            if t.source_id not in cache:
                cache[t.source_id] = self._resolve(t, matcher, index, overrides)
            results.append(cache[t.source_id])
        wanted = [r.track.target_id for r in results if r.track is not None]
        matched = len(wanted)
        counts.tracks += len(results)
        counts.matched += matched

        async with self.db.session() as s:
            row = await s.get(Playlist, summary.source_id)
            assert row is not None
            target_id, cover_key = row.target_id, row.cover_hash
            await self._store_tracks(s, summary.source_id, results)

        name = f"{self.prefix}{summary.name}"
        comment = comment_for(summary.description, self.source.name)
        existing = await self.target.get_playlist(target_id) if target_id else None
        if existing is None and not target_id:
            existing = await self.target.find_own_playlist(name, MARKER)
            if existing is not None:
                rlog.add("INFO", f"{name}: found the playlist made earlier; updating it.")
        created = False
        if existing is None:
            if target_id:
                rlog.add(
                    "WARNING", f"{name}: the {self.target.name} playlist was deleted; recreating."
                )
            target_id = await self.target.create_playlist(name, wanted)
            await self.target.update_details(target_id, name=name, comment=comment)
            counts.created += 1
            created = True
            rlog.add("INFO", f"{name}: created with {matched} of {len(results)} tracks.")
        else:
            changed = False
            if list(existing.track_ids) != wanted:
                await self.target.replace_tracks(existing.target_id, wanted)
                changed = True
            if existing.name != name or summary.snapshot != row.snapshot or not target_id:
                await self.target.update_details(existing.target_id, name=name, comment=comment)
                changed = True
            target_id = existing.target_id
            if changed:
                counts.updated += 1
                rlog.add("INFO", f"{name}: updated, {matched} of {len(results)} tracks.")

        assert target_id is not None
        new_cover_key = _url_key(summary.image_url)
        if (
            not offline
            and self.target.supports_cover_upload
            and summary.image_url
            and (created or new_cover_key != cover_key)
        ):
            # Reading a cover can itself be a rate-limited source request, so an offline
            # re-match leaves covers alone and a cover problem never fails the playlist.
            try:
                cover = await self.source.fetch_cover(summary)
                if cover:
                    await self.target.set_cover(target_id, *cover)
                    counts.covers += 1
                    cover_key = new_cover_key
            except Exception as exc:
                rlog.add("WARNING", f"{name}: cover not uploaded: {exc}")

        async with self.db.session() as s:
            row = await s.get(Playlist, summary.source_id)
            assert row is not None
            row.target_id, row.cover_hash, row.snapshot = target_id, cover_key, summary.snapshot
            row.total, row.matched, row.skipped = len(results), matched, playlist.skipped
            row.status, row.error, row.last_synced_at = "synced", None, utcnow()

    async def _store_tracks(self, s: Any, playlist_id: str, results: list[MatchResult]) -> None:
        ids = list({r.source.source_id for r in results})
        existing = (
            {
                t.source_id: t
                for t in (await s.scalars(select(Track).where(Track.source_id.in_(ids)))).all()
            }
            if ids
            else {}
        )
        now = utcnow()
        for r in results:
            t = r.source
            row = existing.get(t.source_id)
            if row is None:
                row = Track(source_id=t.source_id, first_seen=now)
                s.add(row)
                existing[t.source_id] = row
            row.title, row.artists, row.album = t.title, list(t.artists), t.album
            row.album_artist, row.album_date, row.album_total = (
                t.album_artist,
                t.album_date,
                t.album_total,
            )
            row.track_number, row.disc_number = t.track_number, t.disc_number
            row.duration_ms, row.isrc, row.url = t.duration_ms, t.isrc, t.url
            row.target_id = r.track.target_id if r.track else None
            row.method, row.score, row.reason = r.method.value, r.score, r.reason
            row.matched_label = _label(r.track) if r.track else None
            row.candidates = (
                [
                    {
                        "id": c.track.target_id,
                        "label": _label(c.track),
                        "score": c.score,
                        "duration": c.track.duration_s,
                    }
                    for c in r.candidates
                ]
                if not r.track
                else []
            )
            row.updated_at = now
        await s.execute(delete(PlaylistTrack).where(PlaylistTrack.playlist_id == playlist_id))
        s.add_all(
            PlaylistTrack(playlist_id=playlist_id, position=i, track_id=r.source.source_id)
            for i, r in enumerate(results)
        )
