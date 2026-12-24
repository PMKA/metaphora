from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
from collections.abc import Awaitable, Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import StringConstraints
from sqlalchemy import func, or_, select

from metaphora import __version__
from metaphora.acquire.albums import (
    AlbumInfo,
    AlbumSelection,
    compute_album_info,
    plan_albums,
)
from metaphora.acquire.download import (
    LIBRARY_CHECK_INLINE_MAX,
    PAUSE_RATE_LIMIT,
    REFUSED_STATUSES,
    Downloader,
    PauseState,
)
from metaphora.acquire.enqueue_jobs import EnqueueJob
from metaphora.acquire.lidarr import LidarrError
from metaphora.acquire.links import store_links
from metaphora.acquire.resolve_store import (
    queue_matches,
    reason_bucket,
    reason_label,
    record_from_outcome,
    upsert_record,
)
from metaphora.acquire.sources import (
    PROVIDERS,
    declared_qualities,
    spec_for,
)
from metaphora.acquire.tidal import (
    TidalAlbum,
    TidalCatalog,
    TidalError,
    TidalFetcher,
    TidalLoginState,
    TidalRateLimited,
    TidalStatus,
    TidalTrack,
    cover_url,
    is_tidal_link,
    parse_tidal_link,
)
from metaphora.api import schemas as S
from metaphora.api.session import (
    clear_session_cookie,
    cookie_token,
    is_secure,
    set_session_cookie,
)
from metaphora.core.auth import PENDING_MINUTES, SESSION_DAYS
from metaphora.core.http import HttpError
from metaphora.core.models import SourceTrack
from metaphora.core.schedule import Schedule, ScheduleError, Scheduler
from metaphora.db.tables import (
    AlbumGroup,
    Download,
    Import,
    Override,
    Playlist,
    PlaylistTrack,
    ResolveResult,
    Run,
    Track,
    User,
    utcnow,
)
from metaphora.security import totp_uri
from metaphora.services import Services
from metaphora.sources.spotify import NotConnected, SpotifySource
from metaphora.sources.spotify.link import InvalidPlaylistLink
from metaphora.sources.spotify.source import PlaylistUnavailable

log = logging.getLogger(__name__)
# More tracks than this are queued in the background and the POST answers at once.
ASYNC_ENQUEUE_MIN = 100

router = APIRouter(prefix="/api")
_background: set[asyncio.Task[object]] = set()


def services(request: Request) -> Services:
    svc: Services = request.app.state.services
    return svc


Svc = Annotated[Services, Depends(services)]


def _spotify(svc: Services) -> SpotifySource:
    if not isinstance(svc.source, SpotifySource):
        raise HTTPException(400, "Spotify is not configured. Set METAPHORA_SPOTIFY_CLIENT_ID.")
    return svc.source


@router.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/status", response_model=S.Status)
async def status(svc: Svc) -> S.Status:
    s = svc.settings

    async def info(plugin: object | None, name: str) -> S.PluginInfo:
        if plugin is None:
            return S.PluginInfo(name=name, configured=False, detail="Not configured")
        st = await plugin.status()  # type: ignore[attr-defined]
        return S.PluginInfo(
            name=name, configured=True, ready=st.ready, detail=st.detail, account=st.account
        )

    src, tgt = await asyncio.gather(info(svc.source, s.source), info(svc.target, s.target))
    eng = svc.engine
    return S.Status(
        version=__version__,
        source=src,
        target=tgt,
        sync=S.SyncInfo(
            running=bool(eng and eng.running),
            current_run=eng.current_run if eng else None,
            progress=S.SyncProgress(**eng.progress) if eng and eng.progress else None,
            schedule=await _schedule_out(svc) if svc.scheduler else None,
            cooldown_until=await eng.cooldown_until() if eng else None,
        ),
        import_enabled=svc.importer is not None,
        lidarr_enabled=svc.lidarr is not None,
        redirect_uri=s.redirect_uri,
    )


# -- Spotify sign-in -----------------------------------------------------------


@router.get("/auth/spotify/login")
async def spotify_login(svc: Svc) -> dict[str, str]:
    return {"url": await _spotify(svc).auth.begin()}


async def _finish(svc: Services, code: str | None, state: str | None, error: str | None) -> None:
    src = _spotify(svc)
    if error:
        raise HTTPException(400, f"Spotify said: {error}")
    if not code or not state:
        raise HTTPException(400, "That address has no sign-in code in it.")
    try:
        await src.auth.complete(code, state)
    except NotConnected as exc:
        raise HTTPException(400, str(exc)) from exc
    src._me = None
    if svc.engine:
        try:
            await svc.engine.refresh_playlists()
        except Exception:
            log.warning("Could not load playlists right after sign-in", exc_info=True)


@router.get("/auth/spotify/callback")
async def spotify_callback(
    svc: Svc, code: str | None = None, state: str | None = None, error: str | None = None
) -> RedirectResponse:
    try:
        await _finish(svc, code, state, error)
    except HTTPException as exc:
        return RedirectResponse(f"/?error={exc.detail}", status_code=303)
    return RedirectResponse("/?connected=spotify", status_code=303)


@router.post("/auth/spotify/complete", status_code=204)
async def spotify_paste_back(body: S.PasteBack, svc: Svc) -> None:
    """For setups where Spotify can't redirect back here: paste the address it landed on."""
    q = parse_qs(urlparse(body.url.strip()).query)

    def first(key: str) -> str | None:
        values = q.get(key)
        return values[0] if values else None

    await _finish(svc, first("code"), first("state"), first("error"))


@router.post("/auth/spotify/disconnect", status_code=204)
async def spotify_disconnect(svc: Svc) -> None:
    await _spotify(svc).auth.disconnect()


@router.get("/demo/cover/{playlist_id}.png", include_in_schema=False)
async def demo_cover(playlist_id: str, svc: Svc) -> Response:
    from metaphora.sources.demo import DemoSource

    if not isinstance(svc.source, DemoSource):
        raise HTTPException(404)
    summaries = {p.source_id: p for p in await svc.source.list_playlists()}
    if playlist_id not in summaries:
        raise HTTPException(404)
    cover = await svc.source.fetch_cover(summaries[playlist_id])
    assert cover is not None
    return Response(cover[0], media_type=cover[1], headers={"Cache-Control": "max-age=86400"})


# -- Playlists -----------------------------------------------------------------


def _playlist_out(p: Playlist) -> S.PlaylistOut:
    return S.PlaylistOut(
        id=p.source_id,
        name=p.name,
        description=p.description,
        owner=p.owner,
        owned=p.owned_by_user,
        url=p.url,
        image_url=p.image_url,
        enabled=p.enabled,
        present=p.present,
        status=p.status,
        error=p.error,
        total=p.total,
        matched=p.matched,
        skipped=p.skipped,
        synced_at=p.last_synced_at,
        target_id=p.target_id,
        auto_followed=bool(p.auto_followed),
        manual=bool(p.manual),
    )


@router.get("/playlists", response_model=list[S.PlaylistOut])
async def playlists(svc: Svc) -> list[S.PlaylistOut]:
    async with svc.db.session() as s:
        rows = (
            await s.scalars(
                select(Playlist).order_by(Playlist.present.desc(), func.lower(Playlist.name))
            )
        ).all()
    return [_playlist_out(p) for p in rows]


@router.post("/playlists/refresh", response_model=list[S.PlaylistOut])
async def refresh_playlists(svc: Svc) -> list[S.PlaylistOut]:
    if svc.engine is None:
        raise HTTPException(400, "Connect a source and a target first.")
    try:
        await svc.engine.refresh_playlists()
    except NotConnected as exc:
        raise HTTPException(400, str(exc)) from exc
    return await playlists(svc)


@router.post("/playlists/add", response_model=S.PlaylistOut)
async def add_playlist(body: S.PlaylistAdd, svc: Svc) -> S.PlaylistOut:
    """Add a Spotify playlist from a pasted link (also ones the account does not follow)."""
    if svc.engine is None:
        raise HTTPException(400, "Connect a source and a target first.")
    try:
        summary = await svc.engine.add_playlist(body.link)
    except InvalidPlaylistLink as exc:
        raise HTTPException(400, str(exc)) from exc
    except NotImplementedError as exc:
        raise HTTPException(400, str(exc)) from exc
    except NotConnected as exc:
        raise HTTPException(400, str(exc)) from exc
    except PlaylistUnavailable as exc:
        raise HTTPException(404, str(exc)) from exc
    except HttpError as exc:
        log.warning("Adding a playlist by link failed: %s", exc)
        raise HTTPException(502, "Spotify could not be reached. Try again in a moment.") from exc
    async with svc.db.session() as s:
        row = await s.get(Playlist, summary.source_id)
    assert row is not None
    return _playlist_out(row)


@router.patch("/playlists/{playlist_id}", response_model=S.PlaylistOut)
async def patch_playlist(playlist_id: str, body: S.PlaylistPatch, svc: Svc) -> S.PlaylistOut:
    async with svc.db.session() as s:
        p = await s.get(Playlist, playlist_id)
        if p is None:
            raise HTTPException(404, "No such playlist")
        p.enabled = body.enabled
    return _playlist_out(p)


def _track_out(
    svc: Services,
    t: Track,
    o: Override | None,
    position: int | None = None,
    playlists: list[str] | None = None,
) -> S.TrackOut:
    unmatched = t.target_id is None
    return S.TrackOut(
        position=position,
        id=t.source_id,
        title=t.title,
        artists=list(t.artists),
        album=t.album,
        duration_ms=t.duration_ms,
        isrc=t.isrc,
        url=t.url,
        method=t.method,
        score=t.score,
        reason=t.reason,
        matched=t.matched_label,
        target_id=t.target_id,
        ignored=bool(o and o.ignored),
        candidates=t.candidates if unmatched else [],
        links=[
            S.StoreLink(**x)
            for x in store_links(svc.settings.store_links, list(t.artists), t.title, t.album)
        ]
        if unmatched
        else [],
        playlists=playlists or [],
    )


@router.get("/playlists/{playlist_id}/tracks", response_model=list[S.TrackOut])
async def playlist_tracks(playlist_id: str, svc: Svc) -> list[S.TrackOut]:
    async with svc.db.session() as s:
        rows = (
            await s.execute(
                select(PlaylistTrack.position, Track, Override)
                .join(Track, Track.source_id == PlaylistTrack.track_id)
                .outerjoin(Override, Override.source_id == Track.source_id)
                .where(PlaylistTrack.playlist_id == playlist_id)
                .order_by(PlaylistTrack.position)
            )
        ).all()
    return [_track_out(svc, t, o, pos) for pos, t, o in rows]


@router.get("/missing", response_model=list[S.TrackOut])
async def missing(svc: Svc) -> list[S.TrackOut]:
    async with svc.db.session() as s:
        rows = (
            await s.execute(
                select(Track, Override, Playlist.name)
                .join(PlaylistTrack, PlaylistTrack.track_id == Track.source_id)
                .join(Playlist, Playlist.source_id == PlaylistTrack.playlist_id)
                .outerjoin(Override, Override.source_id == Track.source_id)
                .where(
                    Track.target_id.is_(None),
                    Playlist.enabled.is_(True),
                    Playlist.present.is_(True),
                )
                .order_by(func.lower(Track.title))
            )
        ).all()
    grouped: dict[str, tuple[Track, Override | None, list[str]]] = {}
    for t, o, pname in rows:
        if o is not None and o.ignored:
            continue
        entry = grouped.setdefault(t.source_id, (t, o, []))
        if pname not in entry[2]:
            entry[2].append(pname)
    return [_track_out(svc, t, o, playlists=names) for t, o, names in grouped.values()]


@router.put("/tracks/{track_id}/override", status_code=204)
async def set_override(track_id: str, body: S.OverrideIn, svc: Svc) -> None:
    if not body.ignored and not body.target_id:
        raise HTTPException(400, "Give a library track or ignore the track.")
    async with svc.db.session() as s:
        t = await s.get(Track, track_id)
        if t is None:
            raise HTTPException(404, "No such track")
        o = await s.get(Override, track_id) or Override(source_id=track_id)
        o.target_id, o.ignored = (None, True) if body.ignored else (body.target_id, False)
        s.add(o)
        if body.target_id and not body.ignored:
            t.target_id, t.method, t.score = body.target_id, "override", 100.0
            hit = next((c for c in t.candidates if c.get("id") == body.target_id), None)
            t.matched_label = hit["label"] if hit else body.target_id


@router.delete("/tracks/{track_id}/override", status_code=204)
async def clear_override(track_id: str, svc: Svc) -> None:
    async with svc.db.session() as s:
        o = await s.get(Override, track_id)
        if o:
            await s.delete(o)


@router.get("/library/search", response_model=list[S.LibraryHit])
async def library_search(svc: Svc, q: Annotated[str, Query(min_length=2)]) -> list[S.LibraryHit]:
    if svc.target is None:
        raise HTTPException(400, "Target not configured")
    hits = await svc.target.search(SourceTrack("", q, ()), limit=15)
    return [
        S.LibraryHit(
            id=h.target_id, label=f"{h.artist} - {h.title} ({h.album})", duration=h.duration_s
        )
        for h in hits
    ]


# -- Schedule ------------------------------------------------------------------


async def _schedule_out(svc: Services) -> S.ScheduleOut:
    assert svc.scheduler is not None
    sc = svc.scheduler.schedule
    return S.ScheduleOut(
        mode=sc.mode,
        interval_minutes=sc.interval_minutes,
        times=list(sc.times),
        timezone=sc.timezone,
        next_run_at=await svc.scheduler.compute_next(),
    )


def _scheduler(svc: Services) -> Scheduler:
    if svc.scheduler is None:
        raise HTTPException(400, "Connect a source and a target first.")
    return svc.scheduler


@router.get("/schedule", response_model=S.ScheduleOut)
async def get_schedule(svc: Svc) -> S.ScheduleOut:
    _scheduler(svc)
    return await _schedule_out(svc)


@router.put("/schedule", response_model=S.ScheduleOut)
async def put_schedule(body: S.ScheduleIn, svc: Svc) -> S.ScheduleOut:
    scheduler = _scheduler(svc)
    try:
        await scheduler.update(
            Schedule(
                body.mode,
                body.interval_minutes,
                tuple(body.times),
                body.timezone or scheduler.schedule.timezone,
            )
        )
    except ScheduleError as exc:
        raise HTTPException(422, str(exc)) from exc
    return await _schedule_out(svc)


@router.delete("/schedule", response_model=S.ScheduleOut)
async def reset_schedule(svc: Svc) -> S.ScheduleOut:
    await _scheduler(svc).reset()
    return await _schedule_out(svc)


# -- Sync runs -----------------------------------------------------------------


def _sync_done(task: asyncio.Task[object]) -> None:
    _background.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("Sync task failed: %s: %s", exc.__class__.__name__, exc)


@router.post("/sync", status_code=202)
async def start_sync(svc: Svc, body: S.SyncRequest | None = None) -> dict[str, bool]:
    if svc.engine is None:
        raise HTTPException(400, "Connect a source and a target first.")
    if svc.engine.running:
        raise HTTPException(409, "A sync is already running.")
    only = set(body.playlists) if body and body.playlists else None
    offline = bool(body and body.offline)
    task: asyncio.Task[object] = asyncio.create_task(svc.run_sync("manual", only, offline))
    _background.add(task)
    task.add_done_callback(_sync_done)
    await asyncio.sleep(0.05)
    return {"started": True}


def _run_out(r: Run, with_log: bool = False) -> S.RunOut:
    return S.RunOut(
        id=r.id,
        trigger=r.trigger,
        status=r.status,
        started_at=r.started_at,
        finished_at=r.finished_at,
        playlists=r.playlists,
        tracks=r.tracks,
        matched=r.matched,
        created=r.created,
        updated=r.updated,
        covers=r.covers,
        errors=r.errors,
        error=r.error,
        log=r.log if with_log else None,
    )


@router.get("/runs", response_model=list[S.RunOut])
async def runs(svc: Svc, limit: int = 50) -> list[S.RunOut]:
    async with svc.db.session() as s:
        rows = (await s.scalars(select(Run).order_by(Run.id.desc()).limit(min(limit, 500)))).all()
    return [_run_out(r) for r in rows]


@router.get("/runs/{run_id}", response_model=S.RunOut)
async def run_detail(run_id: int, svc: Svc) -> S.RunOut:
    async with svc.db.session() as s:
        r = await s.get(Run, run_id)
    if r is None:
        raise HTTPException(404, "No such run")
    return _run_out(r, with_log=True)


# -- Imports and Lidarr --------------------------------------------------------


@router.get("/imports", response_model=list[S.ImportOut])
async def imports(svc: Svc, limit: int = 100) -> list[S.ImportOut]:
    async with svc.db.session() as s:
        rows = (
            await s.scalars(select(Import).order_by(Import.id.desc()).limit(min(limit, 500)))
        ).all()
    return [S.ImportOut.model_validate(r, from_attributes=True) for r in rows]


@router.post("/lidarr/want")
async def lidarr_want(body: S.LidarrWant, svc: Svc) -> dict[str, str]:
    if svc.lidarr is None:
        raise HTTPException(400, "Lidarr is not configured.")
    try:
        return {"message": await svc.lidarr.want_album(body.artist, body.album)}
    except (LidarrError, HttpError) as exc:
        raise HTTPException(502, str(exc)) from exc


# -- Spotify downloads ---------------------------------------------------------


def _downloader(svc: Services) -> Downloader:
    if svc.downloader is None:
        raise HTTPException(
            400, "Downloads are not enabled: set METAPHORA_INBOX_DIR and METAPHORA_LIBRARY_DIR."
        )
    return svc.downloader


def _album_info_out(info: AlbumInfo, *, album_queued: bool) -> S.AlbumInfoOut:
    def rel_out(status: Any) -> S.AlbumReleaseOut:
        album = status.album
        return S.AlbumReleaseOut(
            album_id=album.id,
            title=album.title,
            artist=album.artist,
            year=album.year,
            track_total=album.track_total or len(album.tracks),
            disc_total=album.disc_total,
            is_compilation=status.is_compilation,
            is_single=status.is_single,
            is_matched=status.is_matched,
            is_default=status.is_default,
        )

    selected = next((r for r in info.releases if r.is_default), None)
    return S.AlbumInfoOut(
        track_id=info.track_id,
        decision=info.decision,
        reason=info.reason,
        tidal_track_id=info.matched.id if info.matched is not None else None,
        release=rel_out(selected) if selected is not None else None,
        releases=[rel_out(r) for r in info.releases],
        tracks=[
            S.AlbumTrackOut(
                tidal_id=t.track.id,
                title=t.track.title,
                artist=t.track.artist,
                track_number=t.track.track_number,
                disc_number=t.track.disc_number,
                duration_s=t.track.duration_s,
                isrc=t.track.isrc,
                in_library=t.in_library,
                missing=t.missing,
                is_song=t.is_song,
            )
            for t in info.tracks
        ],
        in_library=info.in_library,
        missing=info.missing,
        missing_excluding_song=info.missing_excluding_song,
        est_mb=info.est_mb,
        est_minutes=info.est_minutes,
        album_queued=album_queued,
    )


async def _tidal_quality(svc: Services) -> str:
    dl = svc.downloader
    return await dl.source_quality("tidal") if dl is not None else svc.settings.tidal_quality


async def _album_preconditions(svc: Services, dl: Downloader) -> None:
    """Album fill is fetched from the Tidal release, so Tidal must be allowed."""
    if svc.tidal is None or not svc.tidal.configured():
        raise HTTPException(400, "Album fill needs Tidal configured")
    if not await dl.source_enabled("tidal"):
        raise HTTPException(400, "Album fill needs Tidal enabled in Download order")
    if await dl.source_mode() == "single":
        single = await dl.single_source()
        if single is not None and single != "tidal":
            raise HTTPException(
                400, "Album fill needs Tidal; single-source mode allows another source"
            )


async def _album_selections(
    svc: Services,
    dl: Downloader,
    track_ids: list[str],
    *,
    album_id: str | None = None,
) -> list[AlbumSelection]:
    if svc.tidal is None:
        return []
    async with svc.db.session() as s:
        rows = (
            (await s.execute(select(Track).where(Track.source_id.in_(track_ids)))).scalars().all()
        )
    by_id = {t.source_id: t for t in rows}
    presence = svc.album_presence_check()
    quality = await _tidal_quality(svc)
    selections: list[AlbumSelection] = []
    for track_id in track_ids:
        track = by_id.get(track_id)
        if track is None or track.target_id is not None:
            continue
        try:
            info = await compute_album_info(
                svc.tidal,
                track,
                album_id=album_id if len(track_ids) == 1 else None,
                in_library=presence,
                quality=quality,
                hourly_cap=svc.settings.tidal_hourly_cap,
            )
        except TidalError as exc:
            log.warning("Album info for %s failed: %s", track.title, exc)
            continue
        if info.album is None:
            continue
        selections.append(AlbumSelection(album=info.album, song=track, matched=info.matched))
    return selections


async def _album_groups_out(svc: Services, groups: list[AlbumGroup]) -> list[S.AlbumGroupOut]:
    if not groups:
        return []
    ids = [g.id for g in groups]
    async with svc.db.session() as s:
        rows = (await s.scalars(select(Download).where(Download.album_group_id.in_(ids)))).all()
    by_group: dict[int, list[Download]] = {}
    for row in rows:
        if row.album_group_id is not None:
            by_group.setdefault(row.album_group_id, []).append(row)
    out: list[S.AlbumGroupOut] = []
    for group in groups:
        jobs = by_group.get(group.id, [])
        counts = {
            "queued": 0,
            "running": 0,
            "done": 0,
            "failed": 0,
            "refused": 0,
            "cancelled": 0,
            "skipped": 0,
        }
        for job in jobs:
            if job.status in counts:
                counts[job.status] += 1
            elif job.status in REFUSED_STATUSES:
                counts["refused"] += 1
            else:
                counts["failed"] += 1
        to_fetch = len(jobs) - counts["cancelled"]
        if group.cancelled:
            status = "cancelled"
        elif group.paused:
            status = "paused"
        elif counts["queued"] == 0 and counts["running"] == 0:
            status = "done"
        else:
            status = "active"
        out.append(
            S.AlbumGroupOut(
                id=group.id,
                tidal_album_id=group.tidal_album_id,
                title=group.title,
                artist=group.artist,
                year=group.year,
                track_total=group.track_total,
                in_library=group.in_library,
                paused=bool(group.paused),
                cancelled=bool(group.cancelled),
                status=status,
                queued=counts["queued"],
                running=counts["running"],
                done=counts["done"],
                failed=counts["failed"],
                refused=counts["refused"],
                skipped=counts["skipped"],
                cancelled_jobs=counts["cancelled"],
                to_fetch=to_fetch,
                fetched=counts["done"] + counts["skipped"],
                created_at=group.created_at,
                updated_at=group.updated_at,
            )
        )
    return out


@router.get("/downloads", response_model=list[S.DownloadOut])
async def downloads(svc: Svc, limit: int = 200) -> list[S.DownloadOut]:
    cap = min(limit, 500)
    if svc.downloader is not None:
        rows: list[Download] = await svc.downloader.jobs(limit=cap)
    else:
        async with svc.db.session() as s:
            rows = list(
                (
                    await s.scalars(
                        select(Download).order_by(Download.updated_at.desc()).limit(cap)
                    )
                ).all()
            )
    dest_by_name: dict[str, str] = {}
    names = [r.file_name for r in rows if r.file_name]
    if names:
        async with svc.db.session() as s:
            imports = (
                await s.scalars(
                    select(Import).where(Import.file_name.in_(names)).order_by(Import.id)
                )
            ).all()
        for imp in imports:
            if imp.dest_path:
                dest_by_name[imp.file_name] = imp.dest_path
    group_titles: dict[int, str] = {}
    group_ids = sorted({r.album_group_id for r in rows if r.album_group_id is not None})
    if group_ids:
        async with svc.db.session() as s:
            groups = (await s.scalars(select(AlbumGroup).where(AlbumGroup.id.in_(group_ids)))).all()
        group_titles = {g.id: f"{g.artist} — {g.title}" if g.artist else g.title for g in groups}
    return [
        S.DownloadOut(
            id=r.source_id,
            source=r.source,
            title=r.title,
            artists=list(r.artists or []),
            quality=r.quality,
            status=r.status,
            error=r.error,
            file_name=r.file_name,
            bytes_done=r.bytes_done,
            bytes_total_est=r.bytes_total_est,
            bitrate=r.bitrate,
            started_at=r.started_at,
            dest_path=dest_by_name.get(r.file_name) if r.file_name else None,
            provider_id=r.provider_id,
            matched_by=r.matched_by,
            match_score=r.match_score,
            matched_label=r.matched_label,
            attempts=[
                S.DownloadAttemptOut(
                    source=str(entry.get("source", "")),
                    status=str(entry.get("status", "")),
                    reason=str(entry.get("reason", "")),
                )
                for entry in (r.attempts or [])
                if isinstance(entry, dict)
            ],
            pinned=bool(r.pinned),
            album_group_id=r.album_group_id,
            album_title=group_titles.get(r.album_group_id or -1),
            auto=bool(r.auto),
            candidate_tried=list(r.candidate_tried or []),
            alternatives=list(r.alternatives or []),
            created_at=r.created_at,
            updated_at=r.updated_at,
        )
        for r in rows
    ]


@router.post("/downloads/preview", response_model=list[S.DownloadPreviewOut])
async def preview_downloads(body: S.DownloadPreviewIn, svc: Svc) -> list[S.DownloadPreviewOut]:
    """Resolve tracks on Tidal without downloading or queuing anything."""
    if svc.tidal is None:
        raise HTTPException(400, "Tidal is not configured")
    if not body.track_ids:
        raise HTTPException(400, "Give at least one track id")
    async with svc.db.session() as s:
        rows = (
            (await s.execute(select(Track).where(Track.source_id.in_(body.track_ids))))
            .scalars()
            .all()
        )
        tracks = {t.source_id: t for t in rows}
        jobs = (
            await s.scalars(select(Download).where(Download.source_id.in_(body.track_ids)))
        ).all()
    by_track: dict[str, list[Download]] = {}
    for job in jobs:
        by_track.setdefault(job.source_id, []).append(job)
    out: list[S.DownloadPreviewOut] = []
    for track_id in body.track_ids:
        t = tracks.get(track_id)
        if t is None:
            continue
        base = S.DownloadPreviewOut(
            id=t.source_id,
            title=t.title,
            artists=list(t.artists or []),
            album=t.album or "",
            duration_ms=t.duration_ms,
            isrc=t.isrc,
            decision="error",
            reason="",
        )
        existing = by_track.get(track_id, [])
        active = [j for j in existing if j.status in ("queued", "running", "done")]
        if t.target_id is not None:
            out.append(base.model_copy(update={"decision": "already_in_library"}))
            continue
        if active:
            j = active[0]
            out.append(
                base.model_copy(
                    update={
                        "decision": "duplicate_job",
                        "reason": f"Already {j.status} via {j.source}",
                    }
                )
            )
            continue
        try:
            outcome = await svc.tidal.resolve(t)
        except TidalError as exc:
            out.append(base.model_copy(update={"decision": "error", "reason": str(exc)}))
            continue
        record = record_from_outcome(t.source_id, outcome)
        if record is not None:
            await upsert_record(svc.db, record)
        if outcome.status == "matched" and outcome.match is not None:
            match = outcome.match
            out.append(
                base.model_copy(
                    update={
                        "decision": "match",
                        "tidal": S.TidalMatchOut(
                            provider_id=match.provider_id,
                            title=match.track.title,
                            artist=match.track.artist,
                            album=match.track.album,
                            duration_s=match.track.duration_s,
                            isrc=match.track.isrc,
                            method=match.method,
                            score=match.score,
                            label=match.label,
                        ),
                    }
                )
            )
        else:
            out.append(
                base.model_copy(update={"decision": outcome.status, "reason": outcome.reason})
            )
    return out


async def _queue_block(svc: Services) -> tuple[str, datetime | None, list[str]]:
    """Why no download source can be tried right now; empty reason when one is eligible."""
    dl = svc.downloader
    if dl is None or await dl.eligible_sources():
        return "", None, []
    active = await dl.enabled_sources()
    if await dl.source_mode() == "single":
        active = active[:1]
    paused: dict[str, datetime] = {}
    for name in active:
        until = await dl.paused_until(name)
        if until is not None:
            paused[name] = until
    if not active or len(paused) != len(active):
        return "no_source_ready", None, []
    return "paused", max(paused.values()), list(paused)


@router.get("/downloads/enqueue/{job_id}", response_model=S.EnqueueJobOut)
async def enqueue_status(job_id: str, svc: Svc) -> S.EnqueueJobOut:
    """Progress of a background bulk enqueue started by POST /api/downloads."""
    job = _downloader(svc).enqueue_jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "Unknown queue run (the server may have restarted)")
    return S.EnqueueJobOut(
        job_id=job.id,
        status=job.status,
        total=job.total,
        processed=job.processed,
        queued=job.queued,
        error=job.error,
        result=S.DownloadQueueOut(**job.result) if job.status == "done" else None,
    )


@router.post("/downloads", status_code=202)
async def queue_downloads(body: S.DownloadRequest, svc: Svc) -> S.DownloadQueueOut:
    dl = _downloader(svc)
    ids: list[str] = list(body.track_ids or [])
    if body.playlist_ids:
        async with svc.db.session() as s:
            rows = (
                (
                    await s.execute(
                        select(PlaylistTrack.track_id)
                        .join(Track, Track.source_id == PlaylistTrack.track_id)
                        .where(
                            PlaylistTrack.playlist_id.in_(body.playlist_ids),
                            Track.target_id.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
        ids.extend(rows)
    if not ids and not body.track_ids and not body.playlist_ids:
        async with svc.db.session() as s:
            ids = list(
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
    if not ids:
        return S.DownloadQueueOut(queued=0)
    if body.source and not body.retry:
        problem = await _pinned_source_error(svc, body.source)
        if problem:
            raise HTTPException(400, problem)
    album_mode = await dl.current_album_mode()
    include_albums = body.include_albums
    if include_albums is None:
        include_albums = album_mode == "whole_album"
    if body.retry:
        include_albums = False
    if body.album_id and not body.retry:
        include_albums = True
    if include_albums:
        await _album_preconditions(svc, dl)
    # Big lists are queued in the background so no proxy timeout can bite; small ones
    # answer inline with the final counts. The per-track library check is a Navidrome
    # round trip each, so it only runs inline for small lists (the worker repeats it).
    check_library = len(ids) <= LIBRARY_CHECK_INLINE_MAX
    if len(ids) <= ASYNC_ENQUEUE_MIN:
        return await _run_enqueue(
            svc, dl, body, ids, include_albums=include_albums, check_library=check_library
        )

    async def runner(job: EnqueueJob) -> dict[str, object]:
        def progress(processed: int, added: int) -> None:
            job.processed, job.queued = processed, added

        try:
            out = await _run_enqueue(
                svc,
                dl,
                body,
                ids,
                include_albums=include_albums,
                check_library=check_library,
                progress=progress,
            )
        except HTTPException as exc:
            raise RuntimeError(str(exc.detail)) from exc
        job.processed, job.queued = len(ids), out.queued
        return out.model_dump(mode="json")

    job = dl.enqueue_jobs.start(len(ids), runner)
    return S.DownloadQueueOut(queued=0, job_id=job.id, total=job.total)


async def _run_enqueue(
    svc: Services,
    dl: Downloader,
    body: S.DownloadRequest,
    ids: list[str],
    *,
    include_albums: bool,
    check_library: bool,
    progress: Callable[[int, int], None] | None = None,
) -> S.DownloadQueueOut:
    try:
        queued = await dl.enqueue(
            ids,
            quality=body.quality,
            retry=body.retry,
            retry_source=body.source if body.retry else None,
            pinned_source=body.source if not body.retry else None,
            check_library=check_library,
            progress=progress,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    album_tracks_queued = 0
    albums_queued = 0
    album_in_library = 0
    if include_albums and svc.tidal is not None:
        selections = await _album_selections(svc, dl, ids, album_id=body.album_id)
        if selections:
            try:
                outcomes = await dl.enqueue_albums(selections, quality=body.quality)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            album_tracks_queued = sum(o.queued for o in outcomes)
            albums_queued = len([o for o in outcomes if o.queued > 0])
            album_in_library = sum(o.skipped_library for o in outcomes)
    reason: str = ""
    paused_until: datetime | None = None
    paused_sources: list[str] = []
    if queued == 0 and album_tracks_queued == 0 and not body.retry:
        reason, paused_until, paused_sources = await _queue_block(svc)
    return S.DownloadQueueOut(
        queued=queued,
        album_tracks_queued=album_tracks_queued,
        albums_queued=albums_queued,
        album_tracks_in_library=album_in_library,
        reason=reason,
        paused_until=paused_until,
        paused_sources=paused_sources,
    )


SEARCH_PAGE_SIZE = 20
# The library marker is a hint: never let a slow library server hold up the results.
SEARCH_LIBRARY_TIMEOUT_S = 8.0


async def _search_tidal(svc: Services) -> TidalFetcher:
    """The Tidal client, unless Tidal has told us to back off.

    Search shares the download worker's rate-limit pause but never sets one, so
    typing in the search box cannot stop the queue.
    """
    if svc.tidal is None or not svc.tidal.configured():
        raise HTTPException(400, "Tidal is not configured")
    pause = await _downloader(svc).pause_state("tidal")
    if pause is not None and pause.reason == PAUSE_RATE_LIMIT:
        raise HTTPException(429, "Tidal is rate limiting requests. Try again later.")
    return svc.tidal


@contextlib.contextmanager
def _tidal_errors() -> Iterator[None]:
    try:
        yield
    except TidalRateLimited as exc:
        raise HTTPException(
            429, "Tidal is rate limiting requests. Try again in a few minutes."
        ) from exc
    except TidalError as exc:
        raise HTTPException(502, str(exc)) from exc


async def _library_marks[T](
    items: Sequence[T], in_library: Callable[[T], Awaitable[bool]]
) -> list[bool]:
    marks = [False] * len(items)
    gate = asyncio.Semaphore(6)

    async def check(index: int, item: T) -> None:
        async with gate:
            marks[index] = await in_library(item)

    try:
        async with asyncio.timeout(SEARCH_LIBRARY_TIMEOUT_S):
            await asyncio.gather(*(check(i, item) for i, item in enumerate(items)))
    except TimeoutError:
        log.warning("Library check for search results timed out")
    return marks


async def _search_tracks_out(svc: Services, tracks: Sequence[TidalTrack]) -> list[S.SearchTrackOut]:
    presence = svc.album_presence_check()
    marks = await _library_marks(tracks, lambda t: presence(t, t.album, t.album_artist))
    ids = [t.id for t in tracks]
    async with svc.db.session() as s:
        rows = (
            await s.execute(
                select(Download.source_id, Download.provider_id, Download.status).where(
                    Download.source == "tidal",
                    or_(
                        Download.source_id.in_([f"tidal:{i}" for i in ids]),
                        Download.provider_id.in_(ids),
                    ),
                )
            )
        ).all()
    status = {provider_id: state for _, provider_id, state in rows if provider_id}
    status |= {source_id.removeprefix("tidal:"): state for source_id, _, state in rows}
    return [
        S.SearchTrackOut(
            tidal_id=t.id,
            title=t.title,
            artist=", ".join(t.artists),
            album=t.album,
            album_id=t.album_id,
            cover_url=cover_url(t.cover_id, 160),
            duration_s=t.duration_s,
            track_number=t.track_number,
            disc_number=t.disc_number,
            flac=t.flac,
            hires=t.hires,
            available=t.streamable,
            in_library=mark,
            status=status.get(t.id, ""),
        )
        for t, mark in zip(tracks, marks, strict=True)
    ]


async def _search_albums_out(svc: Services, albums: Sequence[TidalAlbum]) -> list[S.SearchAlbumOut]:
    marks = await _library_marks(albums, lambda a: svc.album_in_library(a.title, a.artist))
    return [
        S.SearchAlbumOut(
            album_id=a.id,
            title=a.title,
            artist=a.artist,
            year=a.year,
            track_total=a.track_total,
            cover_url=cover_url(a.cover_id, 160),
            in_library=mark,
        )
        for a, mark in zip(albums, marks, strict=True)
    ]


@router.get("/search", response_model=S.SearchOut)
async def search_tidal(
    svc: Svc,
    q: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300), Query()
    ],
    offset: Annotated[int, Query(ge=0, le=1000)] = 0,
) -> S.SearchOut:
    """Search the Tidal catalog, or open a pasted Tidal track or album link."""
    tidal = await _search_tidal(svc)
    link = parse_tidal_link(q)
    if link is None and is_tidal_link(q):
        raise HTTPException(400, "Only Tidal track and album links can be opened here.")
    with _tidal_errors():
        if link is None:
            found = await tidal.api.search_catalog(q, limit=SEARCH_PAGE_SIZE, offset=offset)
        elif link[0] == "track":
            track = await tidal.api.track(link[1])
            found = TidalCatalog(tracks=(track,), tracks_total=1) if track else TidalCatalog()
        else:
            album = await tidal.api.album(link[1])
            found = TidalCatalog(albums=(album,), albums_total=1) if album else TidalCatalog()
    tracks, albums = await asyncio.gather(
        _search_tracks_out(svc, found.tracks), _search_albums_out(svc, found.albums)
    )
    return S.SearchOut(
        tracks=tracks,
        albums=albums,
        tracks_total=found.tracks_total,
        albums_total=found.albums_total,
        offset=offset if link is None else 0,
        limit=SEARCH_PAGE_SIZE,
    )


@router.get("/search/albums/{album_id}", response_model=S.SearchAlbumDetailOut)
async def search_album(album_id: S.TidalId, svc: Svc) -> S.SearchAlbumDetailOut:
    """A Tidal album with its track list."""
    tidal = await _search_tidal(svc)
    with _tidal_errors():
        album = await tidal.api.album(album_id)
    if album is None:
        raise HTTPException(404, "Tidal does not have this album")
    (head,), tracks = await asyncio.gather(
        _search_albums_out(svc, [album]), _search_tracks_out(svc, album.tracks)
    )
    return S.SearchAlbumDetailOut(**head.model_dump(), tracks=tracks)


@router.post("/downloads/tidal", status_code=202, response_model=S.TidalDownloadOut)
async def download_from_tidal(body: S.TidalDownloadIn, svc: Svc) -> S.TidalDownloadOut:
    """Queue any Tidal track or album, whether or not a playlist contains it."""
    dl = _downloader(svc)
    paused_until = await dl.paused_until("tidal")
    if paused_until is not None:
        return S.TidalDownloadOut(reason="paused", paused_until=paused_until)
    await _search_tidal(svc)
    try:
        with _tidal_errors():
            out = await dl.enqueue_tidal(body.type, body.tidal_id, quality=body.quality)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if out is None:
        raise HTTPException(404, f"Tidal does not have this {body.type}")
    return S.TidalDownloadOut(
        title=out.title,
        artist=out.artist,
        queued=out.queued,
        skipped_existing=out.skipped_existing,
        skipped_library=out.skipped_library,
        skipped_no_flac=out.skipped_no_flac,
        group_paused=out.group_paused,
    )


@router.post("/downloads/album/info", response_model=S.AlbumInfoOut)
async def album_info(body: S.AlbumInfoIn, svc: Svc) -> S.AlbumInfoOut:
    """The matched release, other releases and the missing-track count for one row."""
    if svc.tidal is None or not svc.tidal.configured():
        raise HTTPException(400, "Tidal is not configured")
    async with svc.db.session() as s:
        track = await s.get(Track, body.track_id)
    if track is None:
        raise HTTPException(404, "No such track")
    try:
        info = await compute_album_info(
            svc.tidal,
            track,
            album_id=body.album_id,
            in_library=svc.album_presence_check(),
            quality=await _tidal_quality(svc),
            hourly_cap=svc.settings.tidal_hourly_cap,
        )
    except TidalError as exc:
        raise HTTPException(502, str(exc)) from exc
    album_queued = False
    if info.album is not None and svc.downloader is not None:
        async with svc.db.session() as s:
            album_queued = await svc.downloader._active_album_group(s, info.album.id) is not None
    return _album_info_out(info, album_queued=album_queued)


@router.post("/downloads/albums/plan", response_model=S.AlbumPlanOut)
async def album_plan(body: S.AlbumPlanIn, svc: Svc) -> S.AlbumPlanOut:
    """Cost of "Queue songs + albums" for the selected rows, before confirming."""
    if svc.tidal is None or not svc.tidal.configured():
        raise HTTPException(400, "Tidal is not configured")
    async with svc.db.session() as s:
        rows = (
            (await s.execute(select(Track).where(Track.source_id.in_(body.track_ids))))
            .scalars()
            .all()
        )
    by_id = {t.source_id: t for t in rows}
    ordered = [by_id[i] for i in body.track_ids if i in by_id and by_id[i].target_id is None]
    if not ordered:
        return S.AlbumPlanOut()
    try:
        plan = await plan_albums(
            svc.tidal,
            ordered,
            in_library=svc.album_presence_check(),
            quality=await _tidal_quality(svc),
            hourly_cap=svc.settings.tidal_hourly_cap,
        )
    except TidalError as exc:
        raise HTTPException(502, str(exc)) from exc
    return S.AlbumPlanOut(
        songs=plan.songs,
        albums=plan.albums,
        album_tracks=plan.album_tracks,
        in_library=plan.in_library,
        est_mb=plan.est_mb,
        est_gb=round(plan.est_mb / 1024, 2),
        est_minutes=plan.est_minutes,
        skipped=plan.skipped,
    )


@router.get("/downloads/album-groups", response_model=list[S.AlbumGroupOut])
async def download_album_groups(svc: Svc) -> list[S.AlbumGroupOut]:
    if svc.downloader is not None:
        groups = await svc.downloader.album_groups()
    else:
        async with svc.db.session() as s:
            groups = list(
                (await s.scalars(select(AlbumGroup).order_by(AlbumGroup.id.desc()))).all()
            )
    return await _album_groups_out(svc, groups)


async def _one_album_group(svc: Services, group_id: int) -> S.AlbumGroupOut:
    async with svc.db.session() as s:
        group = await s.get(AlbumGroup, group_id)
    if group is None:
        raise HTTPException(404, "No such album group")
    return (await _album_groups_out(svc, [group]))[0]


@router.post("/downloads/album-groups/{group_id}/pause", response_model=S.AlbumGroupOut)
async def pause_album_group(group_id: int, svc: Svc) -> S.AlbumGroupOut:
    dl = _downloader(svc)
    if await dl.pause_album_group(group_id) is None:
        raise HTTPException(404, "No such album group")
    return await _one_album_group(svc, group_id)


@router.post("/downloads/album-groups/{group_id}/resume", response_model=S.AlbumGroupOut)
async def resume_album_group(group_id: int, svc: Svc) -> S.AlbumGroupOut:
    dl = _downloader(svc)
    if await dl.resume_album_group(group_id) is None:
        raise HTTPException(404, "No such album group")
    return await _one_album_group(svc, group_id)


@router.post("/downloads/album-groups/{group_id}/cancel", response_model=S.AlbumGroupOut)
async def cancel_album_group(group_id: int, svc: Svc) -> S.AlbumGroupOut:
    dl = _downloader(svc)
    if await dl.cancel_album_group(group_id) is None:
        raise HTTPException(404, "No such album group")
    return await _one_album_group(svc, group_id)


def _pause_detail(state: PauseState) -> str:
    """Plain wording for a paused source: only a throttle says rate-limited."""
    until = state.until.isoformat()
    if state.reason == "rate_limit":
        return f"Rate-limited until {until}"
    if state.reason == "manual":
        return f"Paused by you until {until}"
    return f"Paused until {until}"


async def _source_entries(
    svc: Services,
) -> tuple[list[S.SourceOut], str, str | None]:
    """Settings, login/health state and formats for every known source."""
    dl = svc.downloader
    s = svc.settings
    mode = await dl.source_mode() if dl else s.download_source_mode
    if dl:
        order = await dl.source_order()
    else:
        order = list(s.download_source_order or list(PROVIDERS))
        for name in PROVIDERS:
            if name not in order:
                order.append(name)
    single = (await dl.single_source()) if dl else None

    async def enabled_of(name: str) -> bool:
        if dl:
            return await dl.source_enabled(name)
        if name == "tidal":
            return s.tidal_enabled
        if name == "spotify":
            return s.spotify_download_enabled
        return False

    if dl is None:
        enabled_order = [name for name in order if await enabled_of(name)]
        single = enabled_order[0] if enabled_order else None

    async def quality_of(name: str) -> str:
        if dl:
            return await dl.source_quality(name)
        spec = spec_for(name)
        if name == "tidal":
            return s.tidal_quality
        if name == "spotify":
            return s.download_quality
        return spec.default_quality if spec else ""

    async def pause_of(name: str) -> PauseState | None:
        return await dl.pause_state(name) if dl else None

    out: list[S.SourceOut] = []
    for position, name in enumerate(order):
        spec = spec_for(name)
        if spec is None:
            continue
        enabled = await enabled_of(name)
        quality = await quality_of(name)
        pause = await pause_of(name)
        paused_dt = pause.until if pause is not None else None
        pause_reason = pause.reason if pause is not None else None
        allowed = mode == "fallback" or name == single
        base = S.SourceOut(
            name=name,
            label=spec.label,
            description=spec.description,
            enabled=enabled,
            order=position,
            quality=quality,
            login=spec.login_kind,
            allowed=allowed,
        )
        state: str = "unknown"
        if name == "tidal":
            if svc.tidal is None:
                status = TidalStatus(
                    "missing_binary",
                    False,
                    False,
                    False,
                    False,
                    detail="Tidal is not configured",
                )
            else:
                status = await svc.tidal.status()
            try:
                options = await svc.tidal.qualities() if svc.tidal is not None else []
            except Exception:
                options = []
            if not options:
                options = declared_qualities("tidal")
            verified = any(option.available is not None for option in options)
            ready = status.status == "ready" and pause is None
            state = status.status
            detail = status.detail
            if pause is not None:
                state = "rate_limited" if pause.reason == "rate_limit" else "paused"
                detail = _pause_detail(pause)
            out.append(
                base.model_copy(
                    update={
                        "qualities": [
                            S.SourceQualityOut(
                                id=option.id,
                                label=option.label,
                                note=option.note,
                                available=option.available,
                            )
                            for option in options
                        ],
                        "quality_verified": verified,
                        "quality": quality if quality else spec.default_quality,
                        "state": state,
                        "ready": ready,
                        "configured": status.configured,
                        "signed_in": status.signed_in,
                        "expired": status.expired,
                        "binary": status.binary,
                        "detail": detail,
                        "account": status.account,
                        "country": status.country,
                        "paused_until": paused_dt,
                        "pause_reason": pause_reason,
                        "hourly_cap": s.tidal_hourly_cap,
                        "expires_at": status.expires_at,
                        "last_refreshed_at": status.last_refreshed_at,
                        "refresh_available": status.refresh_available,
                    }
                )
            )
            continue
        if name == "spotify":
            options = declared_qualities("spotify")
            configured = isinstance(svc.source, SpotifySource)
            connected = await _spotify_connected(svc)
            binary_ok = dl.bin_path.is_file() if dl else False
            if not configured:
                state, detail = "not_configured", "Set the Spotify app client ID and connect"
            elif not connected:
                state, detail = "not_signed_in", "Not connected — sign in with Spotify in Setup"
            elif pause is not None:
                state = "rate_limited" if pause.reason == "rate_limit" else "paused"
                detail = _pause_detail(pause)
            elif not binary_ok:
                state, detail = "missing_binary", "spotify-lossless binary not found"
            else:
                state = "ready"
                detail = "Signed in to Spotify"
            out.append(
                base.model_copy(
                    update={
                        "qualities": [
                            S.SourceQualityOut(
                                id=option.id,
                                label=option.label,
                                note=option.note,
                                available=option.available,
                            )
                            for option in options
                        ],
                        "quality_verified": False,
                        "quality": quality if quality else spec.default_quality,
                        "state": state,
                        "ready": state == "ready",
                        "configured": configured,
                        "signed_in": connected,
                        "binary": binary_ok,
                        "detail": detail,
                        "account": None,
                        "paused_until": paused_dt,
                        "pause_reason": pause_reason,
                    }
                )
            )
            continue
        out.append(
            base.model_copy(
                update={
                    "qualities": [
                        S.SourceQualityOut(
                            id=option.id,
                            label=option.label,
                            note=option.note,
                            available=option.available,
                        )
                        for option in declared_qualities(name)
                    ],
                    "quality": quality or spec.default_quality,
                    "state": "not_configured",
                    "detail": "This source is not available in this build",
                }
            )
        )
    return out, mode, single


async def _spotify_connected(svc: Services) -> bool:
    if not isinstance(svc.source, SpotifySource):
        return False
    try:
        return await svc.source.auth.connected()
    except Exception:
        return False


async def _pinned_source_error(svc: Services, source: str) -> str | None:
    """Why a per-row source choice cannot be used right now (None when usable)."""
    entries, mode, single = await _source_entries(svc)
    name = source.strip().lower()
    entry = next((e for e in entries if e.name == name), None)
    if entry is None:
        return "Unknown download source"
    if not entry.enabled:
        return f"{entry.label} is disabled in Download order"
    if mode == "single" and not entry.allowed:
        label = next((e.label for e in entries if e.name == single), "another source")
        return f"Single-source mode allows only {label}"
    if not entry.ready:
        return f"{entry.label} is not ready: {entry.detail or entry.state}"
    return None


@router.post("/downloads/{track_id}/candidate")
async def choose_download_candidate(
    track_id: str, body: S.CandidateChoiceIn, svc: Svc
) -> dict[str, int]:
    """Use a reviewed Tidal alternative for this track, or skip the row."""
    if svc.downloader is None:
        raise HTTPException(400, "Downloads are not configured")
    if not body.skip and not body.provider_id:
        raise HTTPException(400, "Pick a candidate or skip the row")
    ok = await svc.downloader.choose_candidate(track_id, body.provider_id, skip=body.skip)
    if not ok:
        raise HTTPException(404, "No track waiting for a Tidal version choice")
    return {"queued": 0 if body.skip else 1}


@router.post("/downloads/cancel-queued", response_model=S.CancelOut)
async def cancel_queued_downloads(svc: Svc) -> S.CancelOut:
    """Cancel every queued row (running jobs finish); rows stay for audit."""
    dl = _downloader(svc)
    return S.CancelOut(cancelled=await dl.cancel_queued())


@router.post("/downloads/{track_id}/cancel", response_model=S.CancelOut)
async def cancel_download_row(track_id: str, body: S.CancelRowIn, svc: Svc) -> S.CancelOut:
    """Cancel one queued row (never a running job); the row stays for audit."""
    dl = _downloader(svc)
    cancelled = await dl.cancel_queued(track_id, body.source)
    if cancelled == 0:
        raise HTTPException(404, "No queued download for this row")
    return S.CancelOut(cancelled=cancelled)


@router.get("/downloads/sources", response_model=S.DownloadSourcesOut)
async def download_sources(svc: Svc) -> S.DownloadSourcesOut:
    source_list, mode, single = await _source_entries(svc)
    return S.DownloadSourcesOut(mode=mode, single_source=single, sources=source_list)


@router.get("/downloads/settings", response_model=S.DownloadSettingsOut)
async def download_settings(svc: Svc) -> S.DownloadSettingsOut:
    from metaphora.acquire.download import QUALITIES

    dl = svc.downloader
    s = svc.settings
    source_list, mode, _single = await _source_entries(svc)
    entries = {entry.name: entry for entry in source_list}
    tidal = entries.get("tidal")
    spotify = entries.get("spotify")
    tidal_paused = tidal.paused_until if tidal else None
    spotify_paused = spotify.paused_until if spotify else None
    legacy_paused = max((p for p in (tidal_paused, spotify_paused) if p is not None), default=None)
    spotify_healthy = spotify.ready if spotify else False
    tidal_enabled = tidal.enabled if tidal else s.tidal_enabled
    spotify_enabled = spotify.enabled if spotify else s.spotify_download_enabled
    tidal_quality = tidal.quality if tidal else s.tidal_quality
    tidal_status_out = S.TidalStatusOut(
        enabled=tidal_enabled,
        healthy=tidal.ready if tidal else False,
        paused_until=tidal_paused,
        pause_reason=tidal.pause_reason if tidal else None,
        configured=tidal.configured if tidal else False,
        signed_in=tidal.signed_in if tidal else False,
        expired=tidal.expired if tidal else False,
        binary=tidal.binary if tidal else False,
        status=tidal.state if tidal else "missing_binary",
        detail=tidal.detail if tidal else "Tidal is not configured",
        account=tidal.account if tidal else None,
        country=tidal.country if tidal else None,
        quality=tidal_quality,
        expires_at=tidal.expires_at if tidal else None,
        last_refreshed_at=tidal.last_refreshed_at if tidal else None,
        refresh_available=tidal.refresh_available if tidal else False,
    )
    spotify_status_out = S.SpotifyStatusOut(
        enabled=spotify_enabled,
        healthy=spotify_healthy and spotify_paused is None,
        paused_until=spotify_paused,
        pause_reason=spotify.pause_reason if spotify else None,
        configured=spotify.configured if spotify else False,
        signed_in=spotify.signed_in if spotify else False,
        detail=spotify.detail if spotify else "",
        account=spotify.account if spotify else None,
        quality=spotify.quality if spotify else s.download_quality,
    )
    return S.DownloadSettingsOut(
        quality=await dl.current_quality() if dl else s.download_quality,
        auto=await dl.auto_enabled() if dl else s.download_auto,
        enabled=s.download_enabled,
        healthy=spotify_healthy,
        qualities=list(QUALITIES),
        workers=await dl.current_workers() if dl else s.download_workers,
        max_auto=await dl.current_auto_limit() if dl else s.download_auto_limit,
        gap_seconds=s.download_gap_seconds,
        paused_until=legacy_paused,
        mode=mode,
        sources=[entry.name for entry in source_list],
        source_list=source_list,
        spotify_enabled=spotify_enabled,
        tidal_enabled=tidal_enabled,
        tidal_quality=tidal_quality,
        tidal_hourly_cap=s.tidal_hourly_cap,
        tidal_concurrency=await dl.current_tidal_concurrency() if dl else s.tidal_concurrency,
        album_mode=await dl.current_album_mode() if dl else "ask",
        tidal=tidal_status_out,
        spotify=spotify_status_out,
    )


@router.put("/downloads/settings", response_model=S.DownloadSettingsOut)
async def put_download_settings(body: S.DownloadSettingsIn, svc: Svc) -> S.DownloadSettingsOut:
    dl = _downloader(svc)
    if body.quality is not None:
        await dl.set_quality(body.quality)
    if body.auto is not None:
        await dl.set_auto(body.auto)
    if body.workers is not None:
        await dl.set_workers(body.workers)
    if body.max_auto is not None:
        await dl.set_auto_limit(body.max_auto)
    if body.mode is not None:
        try:
            await dl.set_source_mode(body.mode)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if body.sources is not None:
        try:
            await dl.set_source_order(list(body.sources))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if body.source_enabled:
        for name, on in body.source_enabled.items():
            try:
                await dl.set_source_enabled(name, on)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
    if body.source_quality:
        for name, quality in body.source_quality.items():
            try:
                await dl.set_source_quality(name, quality)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
    if body.spotify_enabled is not None:
        await dl.set_spotify_enabled(body.spotify_enabled)
    if body.tidal_enabled is not None:
        await dl.set_tidal_enabled(body.tidal_enabled)
    if body.tidal_quality is not None:
        await dl.set_tidal_quality(body.tidal_quality)
    if body.tidal_concurrency is not None:
        await dl.set_tidal_concurrency(body.tidal_concurrency)
    if body.album_mode is not None:
        try:
            await dl.set_album_mode(body.album_mode)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    return await download_settings(svc)


def _login_out(source: str, state: TidalLoginState) -> S.SourceLoginOut:
    return S.SourceLoginOut(
        source=source,
        state=state.state,
        url=state.url,
        code=state.code,
        detail=state.detail,
        started_at=state.started_at,
    )


@router.post("/downloads/sources/{source}/login", response_model=S.SourceLoginOut)
async def start_source_login(source: str, svc: Svc) -> S.SourceLoginOut:
    name = source.strip().lower()
    if name == "tidal":
        if svc.tidal is None:
            raise HTTPException(400, "Tidal is not configured")
        return _login_out("tidal", await svc.tidal.start_login())
    if name == "spotify":
        url = await _spotify(svc).auth.begin()
        return S.SourceLoginOut(
            source="spotify",
            state="redirect",
            url=url,
            detail="Open the Spotify sign-in page to finish connecting",
        )
    raise HTTPException(404, "Unknown download source")


@router.get("/downloads/sources/{source}/login", response_model=S.SourceLoginOut)
async def source_login_state(source: str, svc: Svc) -> S.SourceLoginOut:
    name = source.strip().lower()
    if name == "tidal":
        if svc.tidal is None:
            raise HTTPException(400, "Tidal is not configured")
        return _login_out("tidal", svc.tidal.login_state())
    if name == "spotify":
        connected = await _spotify_connected(svc)
        return S.SourceLoginOut(
            source="spotify",
            state="done" if connected else "idle",
            detail="Signed in to Spotify" if connected else "Not connected",
        )
    raise HTTPException(404, "Unknown download source")


@router.post("/downloads/sources/{source}/login/cancel", response_model=S.SourceLoginOut)
async def cancel_source_login(source: str, svc: Svc) -> S.SourceLoginOut:
    name = source.strip().lower()
    if name == "tidal":
        if svc.tidal is None:
            raise HTTPException(400, "Tidal is not configured")
        return _login_out("tidal", await svc.tidal.cancel_login())
    if name == "spotify":
        return S.SourceLoginOut(source="spotify", state="idle", detail="Nothing to cancel")
    raise HTTPException(404, "Unknown download source")


@router.post("/downloads/tidal/test", response_model=S.TidalTestOut)
async def test_tidal_connection(svc: Svc) -> S.TidalTestOut:
    if svc.tidal is None:
        raise HTTPException(400, "Tidal is not configured")
    ok, status, detail = await svc.tidal.test_connection()
    return S.TidalTestOut(
        ok=ok,
        status=status.status,
        detail=detail,
        account=status.account,
        country=status.country,
    )


# -- Matches (Tidal resolve review) ---------------------------------------------


def _match_out(
    r: ResolveResult, t: Track, playlists: list[str], job: Download | None
) -> S.MatchOut:
    refused = r.decision == "refuse"
    return S.MatchOut(
        id=t.source_id,
        title=t.title,
        artists=list(t.artists or []),
        album=t.album or "",
        duration_ms=t.duration_ms,
        isrc=t.isrc,
        playlists=playlists,
        decision=r.decision,
        method=r.method or "",
        score=r.score,
        reason=r.reason or "",
        reason_key=reason_bucket(r.reason) if refused else "",
        reason_label=reason_label(r.reason) if refused else "",
        tidal_id=r.tidal_id,
        tidal_title=r.tidal_title,
        tidal_artist=r.tidal_artist,
        tidal_duration_s=r.tidal_duration_s,
        tidal_isrc=r.tidal_isrc,
        resolver_version=r.resolver_version,
        resolved_at=r.resolved_at,
        ignored=r.ignored,
        in_library=t.target_id is not None,
        job_status=job.status if job else None,
        job_source=job.source if job else None,
        job_provider_id=job.provider_id if job else None,
    )


@router.get("/matches", response_model=list[S.MatchOut])
async def matches(
    svc: Svc,
    decision: str | None = None,
    method: str | None = None,
    reason: str | None = None,
    playlist: str | None = None,
) -> list[S.MatchOut]:
    """Stored Tidal resolve decisions, joined with the Spotify track and job state."""
    async with svc.db.session() as s:
        pairs = (
            await s.execute(
                select(ResolveResult, Track)
                .join(Track, Track.source_id == ResolveResult.source_id)
                .order_by(func.lower(Track.title), ResolveResult.source_id)
            )
        ).all()
        ids = [t.source_id for _, t in pairs]
        playlists_by: dict[str, list[str]] = {}
        jobs_by: dict[str, Download] = {}
        if ids:
            pl_rows = (
                await s.execute(
                    select(PlaylistTrack.track_id, Playlist.name)
                    .join(Playlist, Playlist.source_id == PlaylistTrack.playlist_id)
                    .where(
                        PlaylistTrack.track_id.in_(ids),
                        Playlist.enabled.is_(True),
                        Playlist.present.is_(True),
                    )
                    .order_by(func.lower(Playlist.name))
                )
            ).all()
            for tid, name in pl_rows:
                names = playlists_by.setdefault(tid, [])
                if name not in names:
                    names.append(name)
            jobs = (
                await s.scalars(
                    select(Download)
                    .where(Download.source_id.in_(ids))
                    .order_by(Download.updated_at.desc())
                )
            ).all()
            for j in jobs:
                cur = jobs_by.get(j.source_id)
                if cur is None or (
                    cur.status not in ("queued", "running", "done")
                    and j.status
                    in (
                        "queued",
                        "running",
                        "done",
                    )
                ):
                    jobs_by[j.source_id] = j
    out: list[S.MatchOut] = []
    for r, t in pairs:
        key = reason_bucket(r.reason) if r.decision == "refuse" else ""
        if decision and r.decision != decision:
            continue
        if method and (r.method or "") != method:
            continue
        if reason and key != reason:
            continue
        names = playlists_by.get(t.source_id, [])
        if playlist and playlist not in names:
            continue
        out.append(_match_out(r, t, names, jobs_by.get(t.source_id)))
    return out


@router.patch("/matches/{track_id}", status_code=204)
async def patch_match(track_id: str, body: S.MatchIgnoredIn, svc: Svc) -> None:
    async with svc.db.session() as s:
        row = await s.get(ResolveResult, track_id)
        if row is None:
            raise HTTPException(404, "No resolve result for that track")
        row.ignored = body.ignored


@router.post("/matches/queue", response_model=S.MatchQueueOut)
async def queue_match_rows(body: S.MatchQueueIn, svc: Svc) -> S.MatchQueueOut:
    dl = _downloader(svc)
    if body.source:
        problem = await _pinned_source_error(svc, body.source)
        if problem:
            raise HTTPException(400, problem)
    try:
        res = await queue_matches(svc.db, dl, body.track_ids, source=body.source)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return S.MatchQueueOut(
        queued=res.queued,
        skipped_not_match=res.skipped_not_match,
        skipped_ignored=res.skipped_ignored,
        skipped_in_library=res.skipped_in_library,
        skipped_already_queued=res.skipped_already_queued,
        skipped_same_tidal=res.skipped_same_tidal,
        skipped_other=res.skipped_other,
    )


@router.post("/matches/{track_id}/unqueue", response_model=S.UnqueueOut)
async def unqueue_match(track_id: str, svc: Svc) -> S.UnqueueOut:
    async with svc.db.session() as s:
        if await s.get(ResolveResult, track_id) is None and await s.get(Track, track_id) is None:
            raise HTTPException(404, "No such track")
        running = (
            await s.scalars(
                select(Download).where(Download.source_id == track_id, Download.status == "running")
            )
        ).all()
        if running:
            raise HTTPException(
                409, "A download is running for this track; it will finish and cannot be unqueued."
            )
        rows = (
            await s.scalars(
                select(Download).where(Download.source_id == track_id, Download.status == "queued")
            )
        ).all()
        removed = len(rows)
        for row in rows:
            await s.delete(row)
    return S.UnqueueOut(removed=removed)


@router.post("/resolve", status_code=202)
async def start_resolve(svc: Svc, body: S.ResolveRequest | None = None) -> dict[str, bool]:
    runner = svc.resolve_runner
    if svc.tidal is None or runner is None:
        raise HTTPException(400, "Tidal is not configured")
    track_ids = body.track_ids if body else None
    force = bool(body and body.force)
    if not runner.start(track_ids, force=force):
        raise HTTPException(409, "A resolve run is already going.")
    await asyncio.sleep(0.02)
    return {"started": True}


@router.get("/resolve/status", response_model=S.ResolveStatusOut)
async def resolve_status(svc: Svc) -> S.ResolveStatusOut:
    runner = svc.resolve_runner
    if runner is None:
        return S.ResolveStatusOut(running=False, total=0, done=0, errors=0)
    st = runner.status()
    return S.ResolveStatusOut(
        running=st.running,
        total=st.total,
        done=st.done,
        errors=st.errors,
        current=st.current,
        started_at=st.started_at,
        finished_at=st.finished_at,
        last_error=st.last_error,
    )


# -- Batch download progress ----------------------------------------------------


def _sources_for(source: str) -> list[str]:
    return ["tidal", "spotify"] if source == "all" else [source]


async def _pause_out(svc: Services) -> S.PauseOut:
    dl = svc.downloader
    tidal = await dl.pause_state("tidal") if dl else None
    spotify = await dl.pause_state("spotify") if dl else None
    times = [p.until for p in (tidal, spotify) if p is not None]
    return S.PauseOut(
        paused=bool(times),
        paused_until=max(times) if times else None,
        tidal_paused_until=tidal.until if tidal else None,
        spotify_paused_until=spotify.until if spotify else None,
        tidal_pause_reason=tidal.reason if tidal else None,
        spotify_pause_reason=spotify.reason if spotify else None,
    )


@router.get("/downloads/progress", response_model=S.DownloadProgressOut)
async def download_progress(svc: Svc) -> S.DownloadProgressOut:
    async with svc.db.session() as s:
        rows = list((await s.scalars(select(Download).order_by(Download.updated_at.desc()))).all())
    now = utcnow()
    since = now - timedelta(hours=1)
    queued = running = done = failed = refused = skipped = 0
    done_last_hour = 0
    bytes_done_total = 0
    last_error_row: Download | None = None
    refused_statuses = tuple(REFUSED_STATUSES)
    for r in rows:
        status = r.status
        if status == "queued":
            queued += 1
        elif status == "running":
            running += 1
        elif status == "done":
            done += 1
            bytes_done_total += int(r.bytes_done or 0)
            if r.updated_at is not None and r.updated_at >= since:
                done_last_hour += 1
        elif status == "failed":
            failed += 1
        elif status == "skipped":
            skipped += 1
        elif status in refused_statuses:
            refused += 1
        if (
            last_error_row is None
            and r.error
            and (status == "failed" or status in refused_statuses)
        ):
            last_error_row = r
    avg_mb = bytes_done_total / done / 1_048_576 if done else None
    remaining = queued + running
    per_hour = float(done_last_hour)
    eta_hours = round(remaining / per_hour, 2) if per_hour > 0 else None
    est_remaining_gb = round(avg_mb * remaining / 1024, 3) if avg_mb is not None else None
    pause = await _pause_out(svc)
    return S.DownloadProgressOut(
        queued=queued,
        running=running,
        done=done,
        failed=failed,
        refused=refused,
        skipped=skipped,
        total=len(rows),
        done_last_hour=done_last_hour,
        per_hour=per_hour,
        eta_hours=eta_hours,
        bytes_done_total=bytes_done_total,
        avg_mb_per_track=round(avg_mb, 2) if avg_mb is not None else None,
        est_remaining_gb=est_remaining_gb,
        paused=pause.paused,
        paused_until=pause.paused_until,
        tidal_paused_until=pause.tidal_paused_until,
        spotify_paused_until=pause.spotify_paused_until,
        tidal_pause_reason=pause.tidal_pause_reason,
        spotify_pause_reason=pause.spotify_pause_reason,
        last_error=last_error_row.error if last_error_row else "",
        last_error_title=last_error_row.title if last_error_row else None,
        last_error_at=last_error_row.updated_at if last_error_row else None,
    )


@router.post("/downloads/pause", response_model=S.PauseOut)
async def pause_downloads(body: S.PauseIn, svc: Svc) -> S.PauseOut:
    dl = _downloader(svc)
    for source in _sources_for(body.source):
        await dl.pause(source, body.minutes)
    return await _pause_out(svc)


@router.post("/downloads/resume", response_model=S.PauseOut)
async def resume_downloads(body: S.ResumeIn, svc: Svc) -> S.PauseOut:
    dl = _downloader(svc)
    for source in _sources_for(body.source):
        await dl.resume(source)
    return await _pause_out(svc)


# -- Auto (steady-state auto-fetch + auto-follow) --------------------------------


async def _auto_status(svc: Services) -> S.AutoStatusOut:
    dl = svc.downloader
    s = svc.settings
    store = _dl_kv(svc)
    if dl is not None:
        enabled = await dl.auto_enabled()
        paused = await dl.auto_paused()
        follow = await dl.auto_follow_enabled()
        since = await dl.auto_since()
        max_run = await dl.current_auto_limit()
        album_mode = await dl.current_album_mode()
        raw_last = await dl.auto_last()
    else:
        stored_auto = await store.get("auto")
        enabled = (stored_auto == "1") if stored_auto is not None else s.download_auto
        paused = await store.get("auto_paused") == "1"
        follow = await store.get("auto_follow") == "1"
        since_raw = await store.get("auto_since")
        try:
            since = datetime.fromisoformat(since_raw) if since_raw else None
        except ValueError:
            since = None
        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
        try:
            max_run = (
                max(0, int(await store.get("auto_limit")))
                if await store.get("auto_limit") is not None
                else s.download_auto_limit
            )
        except ValueError:
            max_run = s.download_auto_limit
        album_mode = await store.get("album_mode") or "ask"
        raw_last = None
        last_raw = await store.get("auto_last")
        if last_raw:
            try:
                loaded = json.loads(last_raw)
                raw_last = loaded if isinstance(loaded, dict) else None
            except ValueError:
                raw_last = None
    last_run: S.AutoLastRunOut | None = None
    if raw_last:
        at: datetime | None = None
        if isinstance(raw_last.get("at"), str):
            try:
                at = datetime.fromisoformat(raw_last["at"])
            except ValueError:
                at = None
        last_run = S.AutoLastRunOut(
            at=at,
            queued=int(raw_last.get("queued") or 0),
            albums=int(raw_last.get("albums") or 0),
            album_tracks=int(raw_last.get("album_tracks") or 0),
        )
    async with svc.db.session() as db:
        last_sync_at = await db.scalar(
            select(func.max(Run.finished_at)).where(Run.status.in_(("ok", "partial", "failed")))
        )
        auto_rows = (await db.scalars(select(Download).where(Download.auto.is_(True)))).all()
        all_rows = (await db.scalars(select(Download))).all()
        playlists = (
            await db.scalars(
                select(Playlist)
                .where(Playlist.auto_followed.is_(True), Playlist.present.is_(True))
                .order_by(func.lower(Playlist.name))
            )
        ).all()
    auto_jobs: dict[str, int] = {
        "queued": 0,
        "running": 0,
        "done": 0,
        "failed": 0,
        "refused": 0,
        "skipped": 0,
        "other": 0,
    }
    for row in auto_rows:
        if row.status in auto_jobs:
            auto_jobs[row.status] += 1
        elif row.status in REFUSED_STATUSES:
            auto_jobs["refused"] += 1
        else:
            auto_jobs["other"] += 1
    waiting = {
        "failed": sum(1 for r in all_rows if r.status == "failed"),
        "not_streamable": sum(1 for r in all_rows if r.status == "not_streamable"),
        "needs_review": sum(1 for r in all_rows if r.status == "needs_review"),
    }
    next_sync_at = None
    if svc.scheduler is not None:
        next_sync_at = await svc.scheduler.compute_next()
    return S.AutoStatusOut(
        enabled=enabled,
        paused=paused,
        follow_new_playlists=follow,
        since=since,
        max_per_run=max_run,
        hourly_cap=s.tidal_hourly_cap,
        album_mode=album_mode,
        last_sync_at=last_sync_at,
        next_sync_at=next_sync_at,
        last_run=last_run,
        auto_jobs=auto_jobs,
        waiting=waiting,
        auto_followed_playlists=[
            S.AutoPlaylistOut(
                id=p.source_id,
                name=p.name,
                owner=p.owner,
                url=p.url,
                total=p.total,
                enabled=bool(p.enabled),
                synced_at=p.last_synced_at,
            )
            for p in playlists
        ],
    )


@router.get("/auto", response_model=S.AutoStatusOut)
async def auto_status(svc: Svc) -> S.AutoStatusOut:
    return await _auto_status(svc)


def _dl_kv(svc: Services) -> Any:
    from metaphora.db.engine import DbKeyValueStore

    return DbKeyValueStore(svc.db, prefix="dl:")


@router.put("/auto", response_model=S.AutoStatusOut)
async def put_auto(body: S.AutoSettingsIn, svc: Svc) -> S.AutoStatusOut:
    dl = svc.downloader
    store = _dl_kv(svc)
    if body.enabled is not None:
        if dl is not None:
            await dl.set_auto(body.enabled)
        else:
            if body.enabled:
                was_on = await store.get("auto") == "1" or svc.settings.download_auto
                if not was_on or await store.get("auto_since") is None:
                    await store.set("auto_since", utcnow().isoformat())
            await store.set("auto", "1" if body.enabled else "0")
    if body.paused is not None:
        if dl is not None:
            await dl.set_auto_paused(body.paused)
        else:
            await store.set("auto_paused", "1" if body.paused else "0")
    if body.follow_new_playlists is not None:
        if dl is not None:
            await dl.set_auto_follow(body.follow_new_playlists)
        else:
            await store.set("auto_follow", "1" if body.follow_new_playlists else "0")
    if body.max_per_run is not None:
        if dl is not None:
            await dl.set_auto_limit(body.max_per_run)
        else:
            await store.set("auto_limit", str(max(0, body.max_per_run)))
    return await _auto_status(svc)


@router.post("/auto/playlists/{playlist_id}/unfollow", response_model=S.AutoStatusOut)
async def unfollow_auto_playlist(playlist_id: str, svc: Svc) -> S.AutoStatusOut:
    """Stop syncing an auto-followed playlist. It is never unfollowed automatically."""
    async with svc.db.session() as s:
        playlist = await s.get(Playlist, playlist_id)
        if playlist is None:
            raise HTTPException(404, "No such playlist")
        playlist.enabled = False
        playlist.auto_followed = False
    return await _auto_status(svc)


# -- Browser auth: setup, login, TOTP ------------------------------------------


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    if forwarded:
        return forwarded
    return request.client.host if request.client else "unknown"


def _throttle_key(request: Request, username: str) -> str:
    return f"{_client_ip(request)}:{username.strip().casefold()}"


async def _user_from_session(svc: Services, user_id: int) -> User | None:
    async with svc.db.session() as s:
        return await s.get(User, user_id)


@router.get("/auth/state", response_model=S.AuthState)
async def auth_state(request: Request, svc: Svc) -> S.AuthState:
    has_users = await svc.auth.has_users()
    session = await svc.auth.get_session(cookie_token(request))
    if session is not None:
        user = await _user_from_session(svc, session.user_id)
        if user is not None:
            if session.pending:
                return S.AuthState(
                    needs_setup=False,
                    authenticated=False,
                    pending_totp=True,
                    username=user.username,
                    csrf_token=session.csrf_token,
                    enrolled=bool(user.recovery_codes),
                )
            return S.AuthState(
                needs_setup=False,
                authenticated=True,
                username=user.username,
                csrf_token=session.csrf_token,
                enrolled=bool(user.recovery_codes),
            )
    return S.AuthState(needs_setup=not has_users, authenticated=False)


@router.post("/auth/setup", response_model=S.SetupOut)
async def auth_setup(request: Request, response: Response, body: S.SetupIn, svc: Svc) -> S.SetupOut:
    if await svc.auth.has_users():
        raise HTTPException(400, "Setup has already been completed. Sign in instead.")
    try:
        user, secret = await svc.auth.setup(body.token, body.username, body.password)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    token, session = await svc.auth.create_session(user.id, pending=True)
    set_session_cookie(response, token, PENDING_MINUTES * 60, is_secure(request))
    return S.SetupOut(
        csrf_token=session.csrf_token,
        totp_secret=secret,
        otpauth_uri=totp_uri(user.username, secret),
    )


@router.get("/auth/setup/totp-secret", response_model=S.TotpSecretOut)
async def auth_setup_totp_secret(request: Request, svc: Svc) -> S.TotpSecretOut:
    session = await svc.auth.get_session(cookie_token(request))
    if session is None or not session.pending:
        raise HTTPException(401, "Sign in again")
    csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not secrets.compare_digest(csrf, session.csrf_token):
        raise HTTPException(403, "Bad CSRF token")
    user = await _user_from_session(svc, session.user_id)
    if user is None:
        raise HTTPException(401, "Sign in again")
    if user.recovery_codes:
        raise HTTPException(400, "Enrolment is already complete")
    secret = svc.auth.user_totp_secret(user)
    if secret is None:
        raise HTTPException(400, "TOTP secret is unreadable; reset the user")
    return S.TotpSecretOut(
        username=user.username, totp_secret=secret, otpauth_uri=totp_uri(user.username, secret)
    )


@router.post("/auth/login", response_model=S.LoginOut)
async def auth_login(request: Request, response: Response, body: S.LoginIn, svc: Svc) -> S.LoginOut:
    if not await svc.auth.has_users():
        raise HTTPException(400, "No user yet. Use the first-run setup token.")
    key = _throttle_key(request, body.username)
    user = await svc.auth.authenticate_password(body.username, body.password)
    if user is None:
        await svc.auth.failed_attempt(key)
        raise HTTPException(401, "Wrong username or password")
    svc.auth.clear_failures(key)
    old = cookie_token(request)
    if old:
        await svc.auth.delete_session(old)
    token, session = await svc.auth.create_session(user.id, pending=True)
    set_session_cookie(response, token, PENDING_MINUTES * 60, is_secure(request))
    return S.LoginOut(csrf_token=session.csrf_token)


@router.post("/auth/login/totp", response_model=S.TotpOut)
async def auth_login_totp(
    request: Request, response: Response, body: S.TotpIn, svc: Svc
) -> S.TotpOut:
    current = cookie_token(request)
    session = await svc.auth.get_session(current)
    if session is None or not session.pending or current is None:
        raise HTTPException(401, "Sign in again")
    csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not secrets.compare_digest(csrf, session.csrf_token):
        raise HTTPException(403, "Bad CSRF token")
    user = await _user_from_session(svc, session.user_id)
    if user is None:
        raise HTTPException(401, "Sign in again")
    key = _throttle_key(request, user.username)
    ok, codes = await svc.auth.confirm_second_factor(user, body.code)
    if not ok:
        await svc.auth.failed_attempt(key)
        raise HTTPException(401, "Invalid authentication code")
    svc.auth.clear_failures(key)
    fresh_user = await _user_from_session(svc, user.id) or user
    token, new_session = await svc.auth.rotate_session(current, user.id, pending=False)
    set_session_cookie(response, token, SESSION_DAYS * 86400, is_secure(request))
    return S.TotpOut(
        csrf_token=new_session.csrf_token,
        username=user.username,
        recovery_codes=codes,
        recovery_codes_left=len(fresh_user.recovery_codes or []),
    )


@router.post("/auth/logout", status_code=204)
async def auth_logout(request: Request, svc: Svc) -> Response:
    await svc.auth.delete_session(cookie_token(request))
    out = Response(status_code=204)
    clear_session_cookie(out, is_secure(request))
    return out


# -- Account -------------------------------------------------------------------


async def _current_user(request: Request, svc: Svc) -> User:
    session = getattr(request.state, "session", None)
    if session is None:
        raise HTTPException(401, "Sign in")
    user = await _user_from_session(svc, int(session.user_id))
    if user is None:
        raise HTTPException(401, "Sign in")
    return user


@router.get("/account", response_model=S.AccountOut)
async def account(request: Request, svc: Svc) -> S.AccountOut:
    user = await _current_user(request, svc)
    return S.AccountOut(
        username=user.username,
        recovery_codes_left=len(user.recovery_codes or []),
        created_at=user.created_at,
    )


@router.post("/account/password", status_code=204)
async def account_password(request: Request, body: S.PasswordIn, svc: Svc) -> Response:
    user = await _current_user(request, svc)
    key = _throttle_key(request, user.username)
    try:
        ok = await svc.auth.change_password(user, body.current_password, body.new_password)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if not ok:
        await svc.auth.failed_attempt(key)
        raise HTTPException(400, "Current password is wrong")
    svc.auth.clear_failures(key)
    keep = getattr(request.state, "session_token", "")
    if keep:
        await svc.auth.delete_other_sessions(user.id, keep)
    return Response(status_code=204)


@router.post("/account/totp/reset", response_model=S.TotpSecretOut)
async def account_totp_reset(request: Request, body: S.PasswordOnlyIn, svc: Svc) -> S.TotpSecretOut:
    user = await _current_user(request, svc)
    secret = await svc.auth.reset_totp(user, body.password)
    if secret is None:
        await svc.auth.failed_attempt(_throttle_key(request, user.username))
        raise HTTPException(400, "Password is wrong")
    return S.TotpSecretOut(
        username=user.username, totp_secret=secret, otpauth_uri=totp_uri(user.username, secret)
    )


@router.post("/account/totp/confirm", response_model=S.RecoveryCodesOut)
async def account_totp_confirm(request: Request, body: S.TotpIn, svc: Svc) -> S.RecoveryCodesOut:
    user = await _current_user(request, svc)
    codes = await svc.auth.confirm_totp_setup(user, body.code)
    if codes is None:
        await svc.auth.failed_attempt(_throttle_key(request, user.username))
        raise HTTPException(400, "Invalid authentication code")
    svc.auth.clear_failures(_throttle_key(request, user.username))
    return S.RecoveryCodesOut(recovery_codes=codes)


@router.post("/account/recovery-codes", response_model=S.RecoveryCodesOut)
async def account_recovery_codes(
    request: Request, body: S.PasswordOnlyIn, svc: Svc
) -> S.RecoveryCodesOut:
    user = await _current_user(request, svc)
    codes = await svc.auth.regenerate_recovery_codes(user, body.password)
    if codes is None:
        await svc.auth.failed_attempt(_throttle_key(request, user.username))
        raise HTTPException(400, "Password is wrong")
    return S.RecoveryCodesOut(recovery_codes=codes)


# -- UI-managed settings -------------------------------------------------------


async def _settings_out(svc: Services) -> S.SettingsOut:
    s = svc.settings
    tidal_status = await svc.tidal.status() if svc.tidal is not None else None
    return S.SettingsOut(
        spotify_client_id=s.spotify_client_id,
        navidrome_url=s.navidrome_url,
        navidrome_user=s.navidrome_user,
        navidrome_password_set=bool(s.navidrome_password),
        secret_key_source=svc.secret_key_source,
        import_layout=s.import_layout,
        import_multidisc=s.import_multidisc,
        import_subdir=s.import_subdir,
        import_nd_dedup=s.import_nd_dedup,
        tidal_status=tidal_status.status if tidal_status else "missing_binary",
        tidal_signed_in=bool(tidal_status and tidal_status.signed_in),
        tidal_account=tidal_status.account if tidal_status else None,
        tidal_country=tidal_status.country if tidal_status else None,
    )


@router.get("/settings", response_model=S.SettingsOut)
async def get_settings(svc: Svc) -> S.SettingsOut:
    return await _settings_out(svc)


@router.put("/settings", response_model=S.SettingsOut)
async def put_settings(body: S.SettingsIn, svc: Svc) -> S.SettingsOut:
    data = body.model_dump(exclude_unset=True)
    for key, raw in data.items():
        if raw is None:
            continue
        if key == "import_nd_dedup":
            assert isinstance(raw, bool)
            await svc.settings_store.set(key, "true" if raw else "false")
            continue
        assert isinstance(raw, str)
        value = raw if key == "navidrome_password" else raw.strip()
        if key == "import_layout" and not value:
            raise HTTPException(400, "Layout cannot be empty")
        await svc.settings_store.set(key, value)
    await svc.reload_settings()
    return await _settings_out(svc)


@router.post("/settings/import-preview", response_model=S.ImportPreviewOut)
async def import_preview(body: S.ImportPreviewIn, svc: Svc) -> S.ImportPreviewOut:
    from pathlib import Path

    from metaphora.acquire.inbox import destination
    from metaphora.acquire.tags import FileTags

    s = svc.settings
    layout = (body.layout if body.layout is not None else s.import_layout).strip()
    if not layout:
        raise HTTPException(400, "Layout cannot be empty")
    multidisc = body.multidisc or s.import_multidisc
    subdir = body.subdir if body.subdir is not None else s.import_subdir
    sample = FileTags(
        title="Beware of Dogs",
        artist="Florence + The Machine",
        album_artist="Florence + The Machine",
        album="Beware of the Dogs",
        track=3,
        disc=2 if multidisc == "subfolder" else 1,
        year="2019",
    )
    dest = destination(
        Path(""), subdir.strip(), sample, ".flac", layout=layout, multidisc=multidisc, reuse=False
    )
    return S.ImportPreviewOut(path=dest.as_posix())
