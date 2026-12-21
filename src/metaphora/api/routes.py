from __future__ import annotations

import asyncio
import logging
from typing import Annotated
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import func, select

from metaphora import __version__
from metaphora.acquire.download import Downloader
from metaphora.acquire.lidarr import LidarrError
from metaphora.acquire.links import store_links
from metaphora.api import schemas as S
from metaphora.core.http import HttpError
from metaphora.core.models import SourceTrack
from metaphora.core.schedule import Schedule, ScheduleError, Scheduler
from metaphora.db.tables import Import, Override, Playlist, PlaylistTrack, Run, Track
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
    task: asyncio.Task[object] = asyncio.create_task(svc.run_sync("manual", only))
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
    dl = _downloader(svc)
    rows = await dl.jobs(limit=min(limit, 500))
    return [
        S.DownloadOut(
            id=r.source_id,
            title=r.title,
            artists=list(r.artists or []),
            quality=r.quality,
            status=r.status,
            error=r.error,
            file_name=r.file_name,
            created_at=r.created_at,
            updated_at=r.updated_at,
        )
        for r in rows
    ]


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
    return {"queued": await dl.enqueue(ids, quality=body.quality)}


@router.get("/downloads/settings", response_model=S.DownloadSettingsOut)
async def download_settings(svc: Svc) -> S.DownloadSettingsOut:
    from metaphora.acquire.download import QUALITIES

    dl = svc.downloader
    return S.DownloadSettingsOut(
        quality=await dl.current_quality() if dl else svc.settings.download_quality,
        auto=await dl.auto_enabled() if dl else svc.settings.download_auto,
        enabled=svc.settings.download_enabled,
        healthy=dl.healthy() if dl else False,
        qualities=list(QUALITIES),
    )


@router.put("/downloads/settings", response_model=S.DownloadSettingsOut)
async def put_download_settings(body: S.DownloadSettingsIn, svc: Svc) -> S.DownloadSettingsOut:
    dl = _downloader(svc)
    if body.quality is not None:
        await dl.set_quality(body.quality)
    if body.auto is not None:
        await dl.set_auto(body.auto)
    return await download_settings(svc)
