"""Album fill: release picker, library skip, album groups, duplicate guard, pause/cancel."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx
from sqlalchemy import select

from metaphora.acquire.albums import (
    AlbumSelection,
    choose_default_release,
    compute_album_info,
    is_compilation_title,
    plan_albums,
)
from metaphora.acquire.download import Downloader
from metaphora.acquire.tags import read_tags
from metaphora.acquire.tidal import TidalAlbum, TidalFetcher, TidalResolver
from metaphora.config import Settings
from metaphora.core.models import SourcePlaylist, SourcePlaylistSummary, SourceTrack
from metaphora.core.plugins import PluginStatus
from metaphora.core.sync import SyncEngine
from metaphora.db.engine import Database
from metaphora.db.tables import AlbumGroup, Download, KeyValue, Playlist, Track
from tests.conftest import FakeSource, FakeTarget
from tests.test_api import make_app, setup_and_login
from tests.tidal_helpers import (
    FakeApi,
    make_settings,
    make_tagged_flac,
    tidal_album,
    tidal_track,
    wait_for,
    write_auth,
    write_script,
)

TIDDL_PRELUDE = """dir=""
prev=""
for a in "$@"; do
  if [ "$prev" = "-p" ]; then dir="$a"; fi
  prev="$a"
done
mkdir -p "$dir"
"""


def make_album(
    album_id: str, title: str, *, n: int = 4, isrc_prefix: str | None = None
) -> TidalAlbum:
    prefix = isrc_prefix or f"ALB{album_id}"
    tracks = [
        tidal_track(
            f"{album_id}-{i}",
            title="Fake Song" if i == 0 else f"Song {i}",
            artists=("Fake Artist",),
            album=title,
            album_id=album_id,
            duration_s=0,
            isrc=f"{prefix}-{i}",
            track_number=i + 1,
            disc_number=1,
            album_date="2001-05-01",
            album_total=n,
        )
        for i in range(n)
    ]
    return tidal_album(album_id, title, "Fake Artist", year="2001", tracks=tracks, track_total=n)


def song_track(
    source_id: str = "t1", *, isrc: str = "ALBstudio-0", album: str = "Celebrity"
) -> Track:
    return Track(
        source_id=source_id,
        url=f"https://open.spotify.com/track/{source_id}",
        title="Fake Song",
        artists=["Fake Artist"],
        album=album,
        album_artist="Fake Artist",
        isrc=isrc,
        duration_ms=100,
    )


def releases_api() -> tuple[FakeApi, TidalAlbum, TidalAlbum]:
    studio = make_album("studio", "Celebrity")
    comp = tidal_album(
        "compilation",
        "The Collection",
        "Fake Artist",
        year="2004",
        tracks=[
            tidal_track(
                "comp-0",
                title="Fake Song",
                artists=("Fake Artist",),
                album="The Collection",
                album_id="compilation",
                duration_s=0,
                isrc="ALBstudio-0",
                track_number=1,
                album_date="2004-01-01",
                album_total=2,
            ),
            tidal_track(
                "comp-1",
                title="Other Hit",
                artists=("Fake Artist",),
                album="The Collection",
                album_id="compilation",
                duration_s=0,
                isrc="ALBcomp-1",
                track_number=2,
                album_date="2004-01-01",
                album_total=2,
            ),
        ],
        track_total=2,
    )
    comp_track = comp.tracks[0]
    api = FakeApi(
        by_isrc={"ALBSTUDIO-0": [comp_track]},
        default_search=[*comp.tracks, *studio.tracks],
        albums={"studio": studio, "compilation": comp},
    )
    return api, studio, comp


def test_compilation_heuristics() -> None:
    assert is_compilation_title("Greatest Hits")
    assert is_compilation_title("The Collection")
    assert is_compilation_title("Best of 2001")
    assert not is_compilation_title("Celebrity")
    assert not is_compilation_title("No Strings Attached")


async def test_compilation_match_defaults_to_studio_album(tmp_path: Path) -> None:
    api, _studio, comp = releases_api()
    http = httpx.AsyncClient()
    fetcher = TidalFetcher(make_settings(tmp_path), http=http, api=api, resolver=TidalResolver(api))
    seen: list[str] = []

    async def in_library(tt, album_title, album_artist):  # type: ignore[no-untyped-def]
        seen.append(f"{album_title}:{tt.title}")
        return tt.title == "Song 1"

    try:
        track = song_track()
        info = await compute_album_info(fetcher, track, in_library=in_library)
        assert info.decision == "match"
        assert info.album is not None and info.album.id == "studio"  # not the compilation
        assert {r.album.id for r in info.releases} == {"studio", "compilation"}
        by_id = {r.album.id: r for r in info.releases}
        assert by_id["compilation"].is_compilation and by_id["compilation"].is_matched
        assert by_id["studio"].is_default and not by_id["compilation"].is_default
        # 4 tracks: song (track 0) + one already in library (track 1) + 2 missing
        assert len(info.tracks) == 4
        assert info.in_library == 1
        assert info.missing == 3
        assert info.missing_excluding_song == 2
        assert info.est_mb == 48.0  # 2 missing tracks x 24 MB
        assert info.est_minutes == 1.2  # 2 tracks at 100/hour
        # explicit release pick overrides the default
        picked = await compute_album_info(
            fetcher, track, album_id="compilation", in_library=in_library
        )
        assert picked.album is not None and picked.album.id == comp.id
        # only the song on the compilation is missing/covered: 1 other track to fetch
        assert picked.missing_excluding_song == 1
    finally:
        await fetcher.close()


def test_choose_default_release_rules() -> None:
    studio = make_album("s1", "Celebrity")
    other = make_album("s2", "No Strings Attached")
    comp = tidal_album(
        "c1",
        "The Collection",
        tracks=[tidal_track("c1-0", isrc="X")],
        track_total=10,
    )
    single = tidal_album("sg", "Fake Song", tracks=[tidal_track("sg-0", isrc="X")], track_total=1)
    releases = [comp, other, studio, single]
    # matched studio album is kept
    assert choose_default_release(releases, "s1", "Celebrity") == studio
    # matched compilation: prefer the studio album matching the song's own album title
    assert choose_default_release(releases, "c1", "Celebrity") == studio
    assert choose_default_release([comp, other], "c1", "No Strings Attached") == other
    # matched single: studio album wins
    assert choose_default_release([single, studio], "sg", "Celebrity") == studio
    # explicit pick always wins
    assert choose_default_release(releases, "c1", "Celebrity", explicit_album_id="s2") == other
    # no studio album: fall back to the matched one
    assert choose_default_release([comp], "c1", "Celebrity") == comp
    assert choose_default_release([], "c1", "Celebrity") is None


async def test_plan_albums_counts_deduped_albums_and_skips_song(tmp_path: Path) -> None:
    api, _studio, _comp = releases_api()
    http = httpx.AsyncClient()
    fetcher = TidalFetcher(make_settings(tmp_path), http=http, api=api, resolver=TidalResolver(api))

    async def in_library(tt, album_title, album_artist):  # type: ignore[no-untyped-def]
        return tt.title == "Song 1"

    try:
        t1 = song_track("t1", isrc="ALBstudio-0")
        t2 = song_track("t2", isrc="ALBstudio-0")
        plan = await plan_albums(fetcher, [t1, t2], in_library=in_library)
        assert plan.songs == 2
        assert plan.albums == 1  # same studio album queued once
        # 4 album tracks: song (its own job), Song 1 in library, Song 2 + Song 3 to fetch
        assert plan.album_tracks == 2
        assert plan.in_library >= 1
        assert plan.est_mb == (2 + 2) * 24.0
    finally:
        await fetcher.close()


async def _album_env(
    db: Database,
    tmp_path: Path,
    *,
    api: FakeApi,
    library_titles: set[str] | None = None,
    tiddl_body: str | None = None,
) -> tuple[Downloader, TidalFetcher, Settings]:
    tiddl_dir = tmp_path / "tiddl"
    write_auth(tiddl_dir)
    good = make_tagged_flac(
        tmp_path / "good.flac",
        title="Song 2",
        artist="Fake Artist",
        album="Celebrity",
        isrc="ALBstudio-2",
        tracknumber="3/4",
    )
    body = tiddl_body or f"cp '{good}' \"$dir/Fake Artist - Song 2.flac\"\n"
    script = write_script(tmp_path / "tiddl-bin", TIDDL_PRELUDE + body)
    settings = make_settings(tmp_path, tiddl_path=tiddl_dir, tiddl_bin=script)
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(404)))
    fetcher = TidalFetcher(settings, http=http, api=api, resolver=TidalResolver(api))

    async def library_has(track: Track) -> bool:
        return track.title in (library_titles or set())

    dl = Downloader(db, settings, tidal=fetcher, library_has=library_has)
    return dl, fetcher, settings


async def test_enqueue_album_creates_group_and_skips_library_and_song(
    db: Database, tmp_path: Path
) -> None:
    api, studio, _comp = releases_api()
    dl, fetcher, _settings = await _album_env(db, tmp_path, api=api, library_titles={"Song 1"})
    song = song_track("t1")
    async with db.session() as s:
        s.add(song)
    try:
        outcomes = await dl.enqueue_albums(
            [AlbumSelection(album=studio, song=song, matched=studio.tracks[0])]
        )
        assert len(outcomes) == 1
        out = outcomes[0]
        assert out.album_id == "studio"
        assert out.queued == 2  # Song 2 and Song 3
        assert out.skipped_library == 1  # Song 1 already in the library
        assert out.group_id is not None and not out.existing_group
        async with db.session() as s:
            group = await s.get(AlbumGroup, out.group_id)
            assert group is not None
            assert group.title == "Celebrity" and group.track_total == 4
            assert group.in_library == 1
            rows = list((await s.scalars(select_group_downloads(out.group_id))).all())
        ids = {r.source_id for r in rows}
        assert ids == {"tidal:studio-2", "tidal:studio-3"}
        for row in rows:
            assert row.source == "tidal" and row.status == "queued"
            assert row.pinned is True
            assert row.chosen_candidate_id == row.provider_id
            assert row.album == "Celebrity" and row.album_artist == "Fake Artist"
            assert row.isrc and row.duration_ms == 0
            assert row.track_number in (3, 4) and row.album_total == 4
        # duplicate guard: a second request reuses the group and adds nothing
        again = await dl.enqueue_albums(
            [AlbumSelection(album=studio, song=song, matched=studio.tracks[0])]
        )
        assert again[0].existing_group and again[0].group_id == out.group_id
        assert again[0].queued == 0 and again[0].skipped_existing == 2
        async with db.session() as s:
            groups = (await s.scalars(select(AlbumGroup))).all()
        assert len(groups) == 1
    finally:
        await fetcher.close()


def select_group_downloads(group_id: int):  # type: ignore[no-untyped-def]
    from sqlalchemy import select

    return select(Download).where(Download.album_group_id == group_id)


async def test_album_skips_track_already_queued_under_another_job(
    db: Database, tmp_path: Path
) -> None:
    api, studio, _comp = releases_api()
    dl, fetcher, _settings = await _album_env(db, tmp_path, api=api)
    song = song_track("t1")
    async with db.session() as s:
        s.add(song)
        # studio-2 is already queued as an ordinary Tidal job (different source_id)
        s.add(
            Download(
                source_id="other-spotify-id",
                source="tidal",
                url="https://tidal.com/track/studio-2",
                title="Song 2",
                artists=["Fake Artist"],
                quality="high",
                status="queued",
                provider_id="studio-2",
            )
        )
    try:
        outcomes = await dl.enqueue_albums(
            [AlbumSelection(album=studio, song=song, matched=studio.tracks[0])]
        )
        assert outcomes[0].queued == 2  # Song 1 and Song 3; Song 2 is covered elsewhere
        assert outcomes[0].skipped_existing == 1
        async with db.session() as s:
            child_ids = {
                r.source_id
                for r in (await s.scalars(select_group_downloads(outcomes[0].group_id))).all()
            }
        assert "tidal:studio-2" not in child_ids
        assert child_ids == {"tidal:studio-1", "tidal:studio-3"}
    finally:
        await fetcher.close()


async def test_isrc_less_song_copy_is_not_queued_twice(db: Database, tmp_path: Path) -> None:
    api, studio, _comp = releases_api()
    dl, fetcher, _settings = await _album_env(db, tmp_path, api=api)
    # same title/artist/length as studio-0 but no ISRC on either side
    song = song_track("t1", isrc="")
    song.isrc = None
    song.duration_ms = 0
    no_isrc_album = tidal_album(
        "studio",
        "Celebrity",
        "Fake Artist",
        year="2001",
        tracks=[
            tidal_track(
                "studio-0",
                title="Fake Song",
                artists=("Fake Artist",),
                album="Celebrity",
                album_id="studio",
                duration_s=0,
                isrc="",
                track_number=1,
            ),
            studio.tracks[1],
        ],
        track_total=2,
    )
    no_isrc_album = tidal_album(
        "studio",
        "Celebrity",
        "Fake Artist",
        year="2001",
        tracks=[
            tidal_track(
                "studio-0",
                title="Fake Song",
                artists=("Fake Artist",),
                album="Celebrity",
                album_id="studio",
                duration_s=0,
                isrc=None,
                track_number=1,
            ),
            studio.tracks[1],
        ],
        track_total=2,
    )
    async with db.session() as s:
        s.add(song)
    try:
        outcomes = await dl.enqueue_albums(
            [AlbumSelection(album=no_isrc_album, song=song, matched=None)]
        )
        assert outcomes[0].queued == 1  # only Song 1; Fake Song is the queued song itself
        async with db.session() as s:
            rows = list((await s.scalars(select_group_downloads(outcomes[0].group_id))).all())
        assert [r.source_id for r in rows] == ["tidal:studio-1"]
    finally:
        await fetcher.close()


async def test_album_group_keeps_library_count_when_reused(db: Database, tmp_path: Path) -> None:
    api, studio, _comp = releases_api()
    dl, fetcher, _settings = await _album_env(db, tmp_path, api=api, library_titles={"Song 1"})
    song = song_track("t1")
    async with db.session() as s:
        s.add(song)
    try:
        first = await dl.enqueue_albums(
            [AlbumSelection(album=studio, song=song, matched=studio.tracks[0])]
        )
        lib_map: dict[str, bool] = {}

        async def library_has(track: Track) -> bool:
            return lib_map.get(track.title, False)

        dl.library_has = library_has
        second = await dl.enqueue_albums(
            [AlbumSelection(album=studio, song=song, matched=studio.tracks[0])]
        )
        assert second[0].group_id == first[0].group_id
        async with db.session() as s:
            group = await s.get(AlbumGroup, first[0].group_id)
            assert group is not None and group.in_library == 1
    finally:
        await fetcher.close()


async def test_album_group_pause_and_cancel_stop_remaining_jobs_only(
    db: Database, tmp_path: Path
) -> None:
    api, studio, _comp = releases_api()
    dl, fetcher, _settings = await _album_env(db, tmp_path, api=api)
    song = song_track("t1")
    async with db.session() as s:
        s.add(song)
    try:
        outcomes = await dl.enqueue_albums(
            [AlbumSelection(album=studio, song=song, matched=studio.tracks[0])]
        )
        group_id = outcomes[0].group_id
        assert group_id is not None and outcomes[0].queued == 3

        # paused group: the worker claims nothing from it
        assert await dl.pause_album_group(group_id) is not None
        assert await dl._next_job() is None
        # resume: the worker picks up the first track (marks it running)
        assert await dl.resume_album_group(group_id) is not None
        running = await dl._next_job()
        assert running is not None and running.status == "running"

        # cancel: remaining queued rows stop; the running one is left alone
        assert await dl.cancel_album_group(group_id) is not None
        async with db.session() as s:
            rows = list((await s.scalars(select_group_downloads(group_id))).all())
        by_status = {r.source_id: r.status for r in rows}
        assert by_status[running.source_id] == "running"
        assert sorted(by_status.values()).count("cancelled") == 2
        assert await dl._next_job() is None  # nothing queued left to claim
        # a running job that would requeue (Tidal session pause) stays cancelled
        await dl._requeue(running, "Paused: Tidal session needs attention")
        async with db.session() as s:
            again = await s.get(Download, (running.source_id, running.source))
            assert again is not None and again.status == "cancelled"
        # resuming a cancelled group does not resurrect it
        resumed = await dl.resume_album_group(group_id)
        assert resumed is not None and resumed.cancelled is True
        assert await dl._next_job() is None
    finally:
        await fetcher.close()


async def test_album_child_job_downloads_verifies_and_tags(db: Database, tmp_path: Path) -> None:
    api, studio, _comp = releases_api()
    dl, fetcher, settings = await _album_env(db, tmp_path, api=api)
    song = song_track("t1")
    async with db.session() as s:
        s.add(song)
    try:
        # queue only Song 2 (studio-2) by using an album holding just that track
        only = tidal_album(
            "studio",
            "Celebrity",
            "Fake Artist",
            year="2001",
            tracks=[studio.tracks[2]],
            track_total=4,
        )
        outcomes = await dl.enqueue_albums(
            [AlbumSelection(album=only, song=song, matched=studio.tracks[0])]
        )
        assert outcomes[0].queued == 1
        await dl.start()
        try:
            done = await wait_for(db, "tidal:studio-2", "done", source="tidal", timeout=4.0)
        except AssertionError:
            async with db.session() as s:
                row = await s.get(Download, ("tidal:studio-2", "tidal"))
                print("DEBUG ROW", row.status if row else None, row.error if row else None)
            raise
        assert done.file_name and (settings.inbox_dir / done.file_name).exists()
        assert "ISRC ALBSTUDIO-2" in done.error.upper()
        tags = read_tags(settings.inbox_dir / done.file_name)
        assert tags is not None
        assert tags.title == "Song 2" and tags.album == "Celebrity"
        assert tags.isrc == "ALBstudio-2"
        assert tags.track == 3 and tags.year == "2001"
        await dl.stop()
    finally:
        await fetcher.close()


class _Source:
    name = "spotify"

    def __init__(self, names: list[tuple[str, str]]) -> None:
        self.items = names

    async def status(self) -> PluginStatus:
        return PluginStatus(True)

    async def list_playlists(self) -> list[SourcePlaylistSummary]:
        return [SourcePlaylistSummary(pid, name, track_count=1) for pid, name in self.items]

    async def get_playlist(self, summary: SourcePlaylistSummary) -> SourcePlaylist:
        return SourcePlaylist(summary, [SourceTrack(f"{summary.source_id}-t", "Song", ("Artist",))])

    async def fetch_cover(self, summary: SourcePlaylistSummary) -> tuple[bytes, str] | None:
        return None


async def test_auto_follow_flag_only_marks_new_playlists(db: Database) -> None:
    source = FakeSource()
    source.add("old", "Existing", [SourceTrack("s0", "One", ("Band",))])
    target = FakeTarget([])
    engine = SyncEngine(db, source, target)
    await engine.refresh_playlists()
    async with db.session() as s:
        old = await s.get(Playlist, "old")
        assert old is not None
        assert old.enabled is True and old.auto_followed is False  # today's behaviour
        s.add(KeyValue(key="dl:auto_follow", value="1"))
    source.add("fresh", "New Mix", [SourceTrack("s1", "Two", ("Band",))])
    await engine.refresh_playlists()
    async with db.session() as s:
        fresh = await s.get(Playlist, "fresh")
        assert fresh is not None
        assert fresh.enabled is True and fresh.auto_followed is True
        old = await s.get(Playlist, "old")
        assert old is not None and old.auto_followed is False
        # unfollowing manually is never undone by a later refresh
        fresh.enabled, fresh.auto_followed = False, False
    await engine.refresh_playlists()
    async with db.session() as s:
        fresh = await s.get(Playlist, "fresh")
        assert fresh is not None
        assert fresh.enabled is False and fresh.auto_followed is False


def _sql_app(tmp_path: Path, fake: FakeApi, **extra: object):  # type: ignore[no-untyped-def]
    tiddl = tmp_path / "tiddl"
    write_auth(tiddl)
    script = write_script(tmp_path / "tiddl-bin", "exit 0\n")
    client = make_app(
        tmp_path,
        tiddl_path=tiddl,
        tiddl_bin=script,
        inbox_dir=tmp_path / "inbox",
        library_dir=tmp_path / "library",
        download_gap_seconds=0,
        tidal_gap_seconds=0,
        **extra,
    )
    return client, fake


def _db(db_path: Path, sql: str, params: tuple[object, ...] = ()) -> None:
    con = sqlite3.connect(db_path)
    try:
        con.execute(sql, params)
        con.commit()
    finally:
        con.close()


def _insert_track(db_path: Path, source_id: str, **fields: object) -> None:
    _db(
        db_path,
        "INSERT INTO tracks (source_id, title, artists, album, method, score, reason, "
        "candidates, first_seen, updated_at, isrc, duration_ms, target_id, url) "
        "VALUES (?, ?, ?, ?, 'none', 0.0, '', '[]', '2026-01-01', '2026-01-01', ?, ?, ?, ?)",
        (
            source_id,
            fields.get("title", "Fake Song"),
            json.dumps(["Fake Artist"]),
            fields.get("album", "Celebrity"),
            fields.get("isrc", "ALBstudio-0"),
            fields.get("duration_ms", 100),
            fields.get("target_id"),
            fields.get("url", f"https://open.spotify.com/track/{source_id}"),
        ),
    )


def test_api_album_info_settings_queue_and_group_controls(tmp_path: Path) -> None:
    api, _studio, _comp = releases_api()
    client, fake = _sql_app(tmp_path, api)
    with client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        svc = client.app.state.services
        # Stop the background worker: this test drives the queue rows directly and
        # asserts how many queued jobs the album-group cancel stops. A worker that
        # claims a row between the queue and cancel requests would make that count
        # depend on timing (it was flaky on a slow CI runner).
        assert client.portal is not None
        client.portal.call(svc.downloader.stop)
        svc.tidal.resolver = TidalResolver(fake)
        svc.tidal.api = fake
        db_path = tmp_path / "metaphora.db"
        _insert_track(db_path, "t1")

        # default household setting is "ask"
        settings = client.get("/api/downloads/settings").json()
        assert settings["album_mode"] == "ask"
        r = client.put(
            "/api/downloads/settings", json={"album_mode": "whole_album"}, headers=headers
        )
        assert r.status_code == 200 and r.json()["album_mode"] == "whole_album"
        r = client.put("/api/downloads/settings", json={"album_mode": "bogus"}, headers=headers)
        assert r.status_code == 422
        client.put("/api/downloads/settings", json={"album_mode": "ask"}, headers=headers)

        info = client.post("/api/downloads/album/info", json={"track_id": "t1"}, headers=headers)
        assert info.status_code == 200, info.text
        body = info.json()
        assert body["decision"] == "match"
        assert body["release"]["album_id"] == "studio"
        assert body["release"]["title"] == "Celebrity"
        assert body["release"]["year"] == "2001" and body["release"]["track_total"] == 4
        assert body["release"]["disc_total"] == 1
        assert body["missing_excluding_song"] == 3
        assert body["est_mb"] == 72.0
        assert body["est_minutes"] == 1.8
        assert {r["album_id"] for r in body["releases"]} == {"studio", "compilation"}
        assert any(r["is_compilation"] and r["is_matched"] for r in body["releases"])
        assert len(body["tracks"]) == 4 and body["tracks"][0]["is_song"] is True
        # explicit release pick
        picked = client.post(
            "/api/downloads/album/info",
            json={"track_id": "t1", "album_id": "compilation"},
            headers=headers,
        ).json()
        assert picked["release"]["album_id"] == "compilation"

        plan = client.post(
            "/api/downloads/albums/plan", json={"track_ids": ["t1"]}, headers=headers
        )
        assert plan.status_code == 200, plan.text
        p = plan.json()
        assert p["songs"] == 1 and p["albums"] == 1 and p["album_tracks"] == 3

        # queue song + album (explicit include_albums)
        q = client.post(
            "/api/downloads",
            json={"track_ids": ["t1"], "include_albums": True},
            headers=headers,
        )
        assert q.status_code == 202, q.text
        qb = q.json()
        assert qb["queued"] == 1 and qb["album_tracks_queued"] == 3 and qb["albums_queued"] == 1
        groups = client.get("/api/downloads/album-groups").json()
        assert len(groups) == 1
        g = groups[0]
        assert g["title"] == "Celebrity" and g["artist"] == "Fake Artist"
        assert g["track_total"] == 4 and g["to_fetch"] == 3 and g["queued"] == 3
        assert g["status"] == "active"
        jobs = client.get("/api/downloads").json()
        album_jobs = [j for j in jobs if j["album_group_id"] == g["id"]]
        assert len(album_jobs) == 3 and album_jobs[0]["album_title"] == "Fake Artist — Celebrity"
        # duplicate guard over the API: second call adds no tracks and no group
        q2 = client.post(
            "/api/downloads",
            json={"track_ids": ["t1"], "include_albums": True},
            headers=headers,
        ).json()
        assert (
            q2["album_tracks_queued"] == 0
            and len(client.get("/api/downloads/album-groups").json()) == 1
        )
        # a skipped child counts as fetched, so progress can reach 100%
        con = sqlite3.connect(db_path)
        try:
            con.execute(
                "UPDATE downloads SET status = 'skipped' WHERE source_id = ("
                "SELECT source_id FROM downloads WHERE album_group_id = ? LIMIT 1)",
                (g["id"],),
            )
            con.commit()
        finally:
            con.close()
        g2 = client.get("/api/downloads/album-groups").json()[0]
        assert g2["skipped"] == 1 and g2["fetched"] == 1 and g2["to_fetch"] == 3
        # pause -> paused, cancel -> cancelled and remaining jobs stopped
        paused = client.post(f"/api/downloads/album-groups/{g['id']}/pause", headers=headers)
        assert paused.status_code == 200 and paused.json()["status"] == "paused"
        resumed = client.post(f"/api/downloads/album-groups/{g['id']}/resume", headers=headers)
        assert resumed.json()["status"] == "active"
        cancelled = client.post(f"/api/downloads/album-groups/{g['id']}/cancel", headers=headers)
        assert cancelled.status_code == 200
        cb = cancelled.json()
        assert cb["status"] == "cancelled" and cb["cancelled_jobs"] == 2 and cb["queued"] == 0
        jobs = client.get("/api/downloads").json()
        statuses = {j["status"] for j in jobs if j["album_group_id"] == g["id"]}
        assert statuses == {"cancelled", "skipped"}


def test_api_album_info_reports_real_track_and_disc_counts(tmp_path: Path) -> None:
    """The panel gets the item-list total and disc count, not only metadata counts."""
    album = tidal_album(
        "double",
        "Double Album",
        "Fake Artist",
        year="2002",
        disc_total=2,
        tracks=[
            tidal_track(
                f"double-{disc}-{num}",
                title="Fake Song" if (disc, num) == (1, 1) else f"Disc {disc} Song {num}",
                artists=("Fake Artist",),
                album="Double Album",
                album_id="double",
                duration_s=0,
                isrc="ALBstudio-0" if (disc, num) == (1, 1) else f"DBL-{disc}-{num}",
                track_number=num,
                disc_number=disc,
                album_date="2002-01-01",
                album_total=4,
            )
            for disc in (1, 2)
            for num in (1, 2)
        ],
        track_total=4,
    )
    api = FakeApi(default_search=list(album.tracks), albums={"double": album})
    client, fake = _sql_app(tmp_path, api)
    with client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        svc = client.app.state.services
        svc.tidal.resolver = TidalResolver(fake)
        svc.tidal.api = fake
        _insert_track(tmp_path / "metaphora.db", "t1")
        r = client.post("/api/downloads/album/info", json={"track_id": "t1"}, headers=headers)
        assert r.status_code == 200, r.text
        body = r.json()
    rel = body["release"]
    assert rel["album_id"] == "double"
    assert rel["track_total"] == 4 and rel["disc_total"] == 2
    assert [t["disc_number"] for t in body["tracks"]] == [1, 1, 2, 2]
    assert [t["track_number"] for t in body["tracks"]] == [1, 2, 1, 2]
    assert {r["disc_total"] for r in body["releases"]} == {2}


def test_api_album_not_available_without_tidal(tmp_path: Path) -> None:
    with make_app(
        tmp_path,
        inbox_dir=tmp_path / "inbox",
        library_dir=tmp_path / "library",
        download_gap_seconds=0,
    ) as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        db_path = tmp_path / "metaphora.db"
        _insert_track(db_path, "t1")
        r = client.post("/api/downloads/album/info", json={"track_id": "t1"}, headers=headers)
        assert r.status_code == 400
        r = client.post(
            "/api/downloads", json={"track_ids": ["t1"], "include_albums": True}, headers=headers
        )
        assert r.status_code == 400 and "Tidal" in r.json()["detail"]
