"""Resolve results store, reason labels, background runner and match queueing.

One row per Spotify track in ``resolve_results`` holds the resolver's decision
(match/refuse) for Tidal, so both the app's preview/resolve and the bulk
dry-resolve script share it: the Matches review reads it and a re-run skips
rows that are already current (same resolver version and fresh enough).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

from sqlalchemy import func, or_, select

from metaphora.acquire.tidal import (
    RESOLVER_VERSION,
    ResolveOutcome,
    TidalError,
    TidalRateLimited,
    TidalUnauthorized,
)
from metaphora.db.engine import Database
from metaphora.db.tables import (
    Download,
    Override,
    Playlist,
    PlaylistTrack,
    ResolveResult,
    Track,
)

if TYPE_CHECKING:
    from metaphora.acquire.download import Downloader

log = logging.getLogger(__name__)

# How long a stored resolve decision counts as current unless --force is given.
RESOLVE_MAX_AGE_DAYS = 14

REASON_BUCKETS = {
    "No Tidal search results": "no_match",
    "no close match": "no_match",
    "nothing to compare": "no_match",
    "only Dolby Atmos-only Tidal candidates": "atmos_only",
    "only ISRC-conflicting Tidal candidates": "isrc_conflict",
    "only ISRC-length-conflicting Tidal candidates": "isrc_length_conflict",
    "only ISRC-conflicting or length-conflicting Tidal candidates": "isrc_conflict_or_length",
    "different length": "different length",
    "different artist": "different artist",
    "different version": "different version",
    "two close candidates": "ambiguous",
}

REASON_LABELS = {
    "no_match": "No close match on Tidal",
    "atmos_only": "Only Dolby Atmos versions on Tidal",
    "isrc_conflict": "ISRC points to a different track",
    "isrc_length_conflict": "Same ISRC, different length",
    "isrc_conflict_or_length": "Candidates have ISRC or length conflicts",
    "different length": "Closest match is a different length",
    "different artist": "Closest match is by a different artist",
    "different version": "Closest match is a different version",
    "ambiguous": "Two close candidates, not sure which",
}


def reason_bucket(reason: str) -> str:
    text = (reason or "").strip()
    if text in REASON_BUCKETS:
        return REASON_BUCKETS[text]
    return text.lower().replace(" ", "_") or "unknown"


def reason_label(reason: str) -> str:
    text = (reason or "").strip()
    if not text:
        return ""
    return REASON_LABELS.get(reason_bucket(text), text)


@dataclass(frozen=True, slots=True)
class ResolveRecord:
    source_id: str
    decision: str  # "match" | "refuse"
    resolved_at: datetime
    method: str = ""
    score: float | None = None
    reason: str = ""
    tidal_id: str | None = None
    tidal_title: str | None = None
    tidal_artist: str | None = None
    tidal_duration_s: int | None = None
    tidal_isrc: str | None = None
    resolver_version: int = RESOLVER_VERSION
    ignored: bool = False


def record_from_outcome(
    source_id: str,
    outcome: ResolveOutcome,
    *,
    version: int = RESOLVER_VERSION,
    now: datetime | None = None,
) -> ResolveRecord | None:
    """Map a resolver outcome to a store row; None when there is nothing to store."""
    if outcome.status == "already_in_library":
        return None
    at = now or datetime.now(UTC)
    if outcome.status == "matched" and outcome.match is not None:
        match = outcome.match
        track = match.track
        return ResolveRecord(
            source_id=source_id,
            decision="match",
            resolved_at=at,
            method=match.method,
            score=round(float(match.score), 1),
            tidal_id=track.id,
            tidal_title=track.title[:500],
            tidal_artist=track.artist[:500],
            tidal_duration_s=track.duration_s,
            tidal_isrc=track.isrc,
            resolver_version=version,
        )
    return ResolveRecord(
        source_id=source_id,
        decision="refuse",
        resolved_at=at,
        reason=(outcome.reason or outcome.status)[:200],
        resolver_version=version,
    )


def _apply_record(row: ResolveResult, record: ResolveRecord, *, keep_ignored: bool) -> None:
    row.decision = record.decision
    row.method = record.method
    row.score = record.score
    row.reason = record.reason[:200]
    row.tidal_id = record.tidal_id
    row.tidal_title = record.tidal_title
    row.tidal_artist = record.tidal_artist
    row.tidal_duration_s = record.tidal_duration_s
    row.tidal_isrc = record.tidal_isrc
    row.resolver_version = record.resolver_version
    row.resolved_at = record.resolved_at
    if not keep_ignored:
        row.ignored = record.ignored


async def upsert_record(db: Database, record: ResolveRecord) -> None:
    """Store one resolve decision. An existing row keeps the person's skip flag."""
    async with db.session() as s:
        row = await s.get(ResolveResult, record.source_id)
        if row is None:
            row = ResolveResult(source_id=record.source_id, ignored=record.ignored)
            s.add(row)
        _apply_record(row, record, keep_ignored=True)


async def current_ids(
    db: Database,
    *,
    version: int = RESOLVER_VERSION,
    max_age_days: float = RESOLVE_MAX_AGE_DAYS,
    now: datetime | None = None,
) -> set[str]:
    """Track ids whose stored decision is current (same version and fresh enough)."""
    at = now or datetime.now(UTC)
    if max_age_days <= 0:
        return set()
    cutoff = at - timedelta(days=max_age_days)
    async with db.session() as s:
        rows = await s.scalars(
            select(ResolveResult.source_id).where(
                ResolveResult.resolver_version == version,
                ResolveResult.resolved_at >= cutoff,
            )
        )
    return set(rows.all())


async def missing_queueable(db: Database, track_ids: list[str] | None = None) -> list[Track]:
    """Unmatched tracks with a Spotify URL in an enabled, present playlist, no override."""
    in_playlist = (
        select(PlaylistTrack.playlist_id)
        .join(Playlist, Playlist.source_id == PlaylistTrack.playlist_id)
        .where(
            PlaylistTrack.track_id == Track.source_id,
            Playlist.enabled.is_(True),
            Playlist.present.is_(True),
        )
        .exists()
    )
    overridden = (
        select(Override.source_id)
        .where(
            Override.source_id == Track.source_id,
            or_(Override.ignored.is_(True), Override.target_id.is_not(None)),
        )
        .exists()
    )
    stmt = select(Track).where(
        Track.target_id.is_(None),
        Track.url.is_not(None),
        func.trim(Track.url) != "",
        in_playlist,
        ~overridden,
    )
    if track_ids is not None:
        stmt = stmt.where(Track.source_id.in_(track_ids))
    stmt = stmt.order_by(func.lower(Track.title), Track.source_id)
    async with db.session() as s:
        return list((await s.scalars(stmt)).all())


class ResolveSource(Protocol):
    async def resolve(self, track: Track) -> ResolveOutcome: ...


@dataclass(slots=True)
class RunnerStatus:
    running: bool = False
    total: int = 0
    done: int = 0
    errors: int = 0
    current: str = ""
    started_at: datetime | None = None
    finished_at: datetime | None = None
    last_error: str = ""


class ResolveRunner:
    """Background bulk resolve over the queueable missing tracks, resumable via the store."""

    def __init__(
        self,
        db: Database,
        tidal: ResolveSource,
        *,
        version: int = RESOLVER_VERSION,
        max_age_days: float = RESOLVE_MAX_AGE_DAYS,
        gap_seconds: float = 0.6,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self._tidal = tidal
        self.version = version
        self.max_age_days = max_age_days
        self.gap_seconds = gap_seconds
        self._now = clock or (lambda: datetime.now(UTC))
        self._task: asyncio.Task[None] | None = None
        self._status = RunnerStatus()

    @property
    def running(self) -> bool:
        return self._status.running

    def status(self) -> RunnerStatus:
        return self._status

    def start(self, track_ids: list[str] | None = None, *, force: bool = False) -> bool:
        if self._status.running:
            return False
        self._status = RunnerStatus(running=True, started_at=self._now())
        self._task = asyncio.create_task(self._run(track_ids, force), name="resolve-run")
        return True

    async def wait(self) -> None:
        if self._task is not None:
            await self._task

    async def stop(self) -> None:
        task = self._task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run(self, track_ids: list[str] | None, force: bool) -> None:
        st = self._status
        try:
            tracks = await missing_queueable(self.db, track_ids)
            current = (
                set()
                if force
                else await current_ids(
                    self.db,
                    version=self.version,
                    max_age_days=self.max_age_days,
                    now=self._now(),
                )
            )
            todo = tracks if force else [t for t in tracks if t.source_id not in current]
            st.total = len(todo)
            consecutive = 0
            for index, track in enumerate(todo, 1):
                st.current = track.title
                try:
                    outcome = await self._tidal.resolve(track)
                except TidalUnauthorized as exc:
                    st.last_error = f"Tidal authorization failed: {exc}"
                    break
                except TidalRateLimited as exc:
                    st.last_error = f"Tidal rate limit: {exc}"
                    break
                except TidalError as exc:
                    st.errors += 1
                    consecutive += 1
                    st.last_error = f"{track.title}: {exc}"
                    if consecutive >= 3:
                        st.last_error = f"Stopped after 3 Tidal errors: {exc}"
                        break
                    if self.gap_seconds > 0:
                        await asyncio.sleep(self.gap_seconds)
                    continue
                except Exception as exc:
                    log.exception("Resolve failed for %s", track.source_id)
                    st.errors += 1
                    consecutive += 1
                    st.last_error = f"{track.title}: {exc.__class__.__name__}: {exc}"
                    if consecutive >= 3:
                        st.last_error = f"Stopped after 3 errors: {exc}"
                        break
                    if self.gap_seconds > 0:
                        await asyncio.sleep(self.gap_seconds)
                    continue
                consecutive = 0
                record = record_from_outcome(
                    track.source_id, outcome, version=self.version, now=self._now()
                )
                if record is not None:
                    await upsert_record(self.db, record)
                st.done += 1
                if self.gap_seconds > 0 and index < len(todo):
                    await asyncio.sleep(self.gap_seconds)
        except asyncio.CancelledError:
            st.last_error = st.last_error or "Stopped"
            raise
        except Exception as exc:
            log.exception("Resolve run failed")
            st.last_error = f"{exc.__class__.__name__}: {exc}"
        finally:
            st.running = False
            st.current = ""
            st.finished_at = self._now()


@dataclass(slots=True)
class QueueResult:
    queued: int = 0
    skipped_not_match: int = 0
    skipped_ignored: int = 0
    skipped_in_library: int = 0
    skipped_already_queued: int = 0
    skipped_same_tidal: int = 0
    skipped_other: int = 0


async def queue_matches(
    db: Database,
    downloader: Downloader,
    track_ids: list[str] | None = None,
    *,
    source: str | None = None,
) -> QueueResult:
    """Queue ``decision == match`` rows through the app's normal queue path.

    Refused, skipped and in-library rows are never queued; each Tidal track
    id is queued once; tracks with an active or finished job are left alone.
    ``source`` is a one-off per-row choice: only that source is used for the
    job and no fallback is allowed (Tidal-id guards apply only for Tidal).
    """
    explicit = source.strip().lower() if source else None
    result = QueueResult()
    stmt = (
        select(ResolveResult, Track)
        .join(Track, Track.source_id == ResolveResult.source_id)
        .order_by(func.lower(Track.title), ResolveResult.source_id)
    )
    if track_ids is not None:
        stmt = stmt.where(ResolveResult.source_id.in_(track_ids))
    async with db.session() as s:
        selected = [(r, t) for r, t in (await s.execute(stmt)).all()]
        picked = [(r, t) for r, t in selected if r.decision == "match"]
        result.skipped_not_match = len(selected) - len(picked)
        candidate_ids = [t.source_id for _, t in picked]
        existing: dict[str, list[Download]] = {}
        tidal_by_track: dict[str, Download] = {}
        if candidate_ids:
            for job in (
                await s.scalars(select(Download).where(Download.source_id.in_(candidate_ids)))
            ).all():
                existing.setdefault(job.source_id, []).append(job)
                if job.source == "tidal" and job.provider_id:
                    tidal_by_track[job.source_id] = job
        taken_provider: dict[str, str] = {}
        for job in tidal_by_track.values():
            if job.provider_id:
                taken_provider.setdefault(job.provider_id, job.source_id)
        for job in (
            await s.scalars(
                select(Download).where(
                    Download.source == "tidal",
                    Download.status.in_(("queued", "running", "done")),
                    Download.provider_id.is_not(None),
                )
            )
        ).all():
            if job.provider_id:
                taken_provider.setdefault(job.provider_id, job.source_id)
        # A queued job has no provider_id until it starts; use the resolve row of every
        # track with an active or finished download so the same Tidal track is not
        # queued again by a later run.
        active_rows = (
            await s.execute(
                select(ResolveResult.tidal_id, Download.source_id)
                .join(Download, Download.source_id == ResolveResult.source_id)
                .where(
                    Download.status.in_(("queued", "running", "done")),
                    ResolveResult.decision == "match",
                    ResolveResult.tidal_id.is_not(None),
                )
            )
        ).all()
        for tidal_id, source_id in active_rows:
            if tidal_id:
                taken_provider.setdefault(str(tidal_id), str(source_id))

    seen_tidal: set[str] = set()
    to_queue: list[str] = []
    tidal_guards = explicit in (None, "tidal")
    for row, track in picked:
        if row.ignored:
            result.skipped_ignored += 1
            continue
        if track.target_id is not None:
            result.skipped_in_library += 1
            continue
        tidal_id = (row.tidal_id or "").strip()
        if tidal_guards and tidal_id:
            if tidal_id in seen_tidal:
                result.skipped_same_tidal += 1
                continue
            seen_tidal.add(tidal_id)
        if any(
            j.status in ("queued", "running", "done") for j in existing.get(track.source_id, [])
        ):
            result.skipped_already_queued += 1
            continue
        if (
            tidal_guards
            and tidal_id
            and taken_provider.get(tidal_id, track.source_id) != track.source_id
        ):
            result.skipped_same_tidal += 1
            continue
        if not track.url or (tidal_guards and not tidal_id):
            result.skipped_other += 1
            continue
        to_queue.append(track.source_id)

    if to_queue:
        queued = await downloader.enqueue(to_queue, pinned_source=explicit)
        result.queued = queued
        result.skipped_other += max(0, len(to_queue) - queued)
    return result
