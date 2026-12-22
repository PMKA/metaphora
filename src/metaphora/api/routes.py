from __future__ import annotations

import asyncio
import logging
import secrets
from typing import Annotated
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select

from metaphora import __version__
from metaphora.acquire.download import Downloader
from metaphora.acquire.lidarr import LidarrError
from metaphora.acquire.links import store_links
from metaphora.acquire.tidal import TidalError, TidalStatus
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
    Download,
    Import,
    Override,
    Playlist,
    PlaylistTrack,
    Run,
    Track,
    User,
)
from metaphora.security import totp_uri
from metaphora.services import Services
from metaphora.sources.spotify import NotConnected, SpotifySource

log = logging.getLogger(__name__)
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
    task.add_done_callback(_background.discard)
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


@router.post("/downloads", status_code=202)
async def queue_downloads(body: S.DownloadRequest, svc: Svc) -> dict[str, int]:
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
        return {"queued": 0}
    return {"queued": await dl.enqueue(ids, quality=body.quality, retry=body.retry)}


@router.get("/downloads/settings", response_model=S.DownloadSettingsOut)
async def download_settings(svc: Svc) -> S.DownloadSettingsOut:
    from metaphora.acquire.download import QUALITIES

    dl = svc.downloader
    s = svc.settings
    tidal_status: TidalStatus
    if svc.tidal is not None:
        tidal_status = await svc.tidal.status()
    else:
        tidal_status = TidalStatus(
            "missing_binary", False, False, False, False, detail="Tidal is not configured"
        )
    sources = await dl.source_order() if dl else s.download_source_order
    tidal_enabled = await dl.tidal_enabled() if dl else s.tidal_enabled
    spotify_enabled = await dl.spotify_enabled() if dl else s.spotify_download_enabled
    tidal_quality = await dl.tidal_quality() if dl else s.tidal_quality
    tidal_paused = await dl.paused_until("tidal") if dl else None
    spotify_paused = await dl.paused_until("spotify") if dl else None
    legacy_paused = max((p for p in (tidal_paused, spotify_paused) if p is not None), default=None)
    spotify_healthy = dl.healthy() if dl else False
    tidal_healthy = tidal_status.healthy and tidal_paused is None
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
        sources=sources,
        spotify_enabled=spotify_enabled,
        tidal_enabled=tidal_enabled,
        tidal_quality=tidal_quality,
        tidal_hourly_cap=s.tidal_hourly_cap,
        tidal=S.TidalStatusOut(
            enabled=tidal_enabled,
            healthy=tidal_healthy,
            paused_until=tidal_paused,
            configured=tidal_status.configured,
            signed_in=tidal_status.signed_in,
            expired=tidal_status.expired,
            binary=tidal_status.binary,
            status=tidal_status.status,
            detail=tidal_status.detail,
            account=tidal_status.account,
            country=tidal_status.country,
            quality=tidal_quality,
        ),
        spotify=S.SpotifyStatusOut(
            enabled=spotify_enabled,
            healthy=spotify_healthy and spotify_paused is None,
            paused_until=spotify_paused,
        ),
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
    if body.sources is not None:
        try:
            await dl.set_source_order(list(body.sources))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if body.spotify_enabled is not None:
        await dl.set_spotify_enabled(body.spotify_enabled)
    if body.tidal_enabled is not None:
        await dl.set_tidal_enabled(body.tidal_enabled)
    if body.tidal_quality is not None:
        await dl.set_tidal_quality(body.tidal_quality)
    return await download_settings(svc)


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
