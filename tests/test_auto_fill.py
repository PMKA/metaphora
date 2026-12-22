"""Auto-fetch and auto-follow: safe defaults, backlog ignored, cap, pause, album rule."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

from metaphora.acquire.download import Downloader
from metaphora.db.engine import Database
from metaphora.db.tables import Download, Track, utcnow
from tests.test_album_fill import _album_env, _db, _insert_track, _sql_app
from tests.test_api import setup_and_login
from tests.tidal_helpers import FakeApi, tidal_album, tidal_track


def _track(source_id: str, *, first_seen: object, isrc: str = "AUTOISRC") -> Track:
    return Track(
        source_id=source_id,
        url=f"https://open.spotify.com/track/{source_id}",
        title=f"Song {source_id}",
        artists=["Fake Artist"],
        album="Album",
        duration_ms=100,
        isrc=isrc,
        first_seen=first_seen,
    )


async def _add(db: Database, *tracks: Track) -> None:
    async with db.session() as s:
        for t in tracks:
            s.add(t)


async def test_auto_is_off_by_default_and_fetches_nothing(db: Database, tmp_path: Path) -> None:
    from tests.tidal_helpers import make_settings

    dl = Downloader(db, make_settings(tmp_path))
    assert await dl.auto_enabled() is False
    assert await dl.auto_follow_enabled() is False
    await _add(db, _track("new1", first_seen=utcnow()))
    result = await dl.auto_fetch()
    assert result["queued"] == 0 and result.get("skipped") == "off"
    async with db.session() as s:
        assert (await s.scalars(select_downloads())).all() == []
    # enabled without a baseline: first call sets the baseline and records a run
    from metaphora.db.engine import DbKeyValueStore

    await DbKeyValueStore(db, prefix="dl:").set("auto", "1")
    baseline = await dl.auto_fetch()
    assert baseline.get("skipped") == "no baseline" and baseline["queued"] == 0
    last = await dl.auto_last()
    assert last is not None and last["queued"] == 0 and last["at"]


def select_downloads():  # type: ignore[no-untyped-def]
    from sqlalchemy import select

    return select(Download)


async def test_auto_ignores_preexisting_backlog_and_queues_only_new_tracks(
    db: Database, tmp_path: Path
) -> None:
    from tests.tidal_helpers import make_settings

    dl = Downloader(db, make_settings(tmp_path))
    await _add(db, _track("old1", first_seen=utcnow() - timedelta(hours=2)))
    await dl.set_auto(True)
    since = await dl.auto_since()
    assert since is not None
    await _add(
        db,
        _track("new1", first_seen=since + timedelta(seconds=1)),
        _track("new2", first_seen=since + timedelta(seconds=2)),
    )
    result = await dl.auto_fetch()
    assert result["queued"] == 2
    async with db.session() as s:
        rows = (await s.scalars(select_downloads())).all()
    assert {r.source_id for r in rows} == {"new1", "new2"}
    assert all(r.auto is True for r in rows)
    # never touches the backlog track
    assert "old1" not in {r.source_id for r in rows}


async def test_auto_respects_per_run_cap_and_never_retries_attempted_tracks(
    db: Database, tmp_path: Path
) -> None:
    from tests.tidal_helpers import make_settings

    dl = Downloader(db, make_settings(tmp_path))
    await dl.set_auto(True)
    since = await dl.auto_since()
    assert since is not None
    await _add(
        db,
        *[_track(f"n{i}", first_seen=since + timedelta(seconds=i + 1)) for i in range(3)],
    )
    await dl.set_auto_limit(2)
    first = await dl.auto_fetch()
    assert first["queued"] == 2
    async with db.session() as s:
        rows = (await s.scalars(select_downloads())).all()
        rows[0].status = "failed"
    # the next run picks up the remaining new track, never the failed one again
    second = await dl.auto_fetch()
    assert second["queued"] == 1
    third = await dl.auto_fetch()
    assert third["queued"] == 0
    async with db.session() as s:
        rows = (await s.scalars(select_downloads())).all()
    assert sorted(r.source_id for r in rows) == ["n0", "n1", "n2"]
    assert all(r.auto is True for r in rows)


async def test_pause_auto_stops_auto_fetch_but_keeps_manual_queue(
    db: Database, tmp_path: Path
) -> None:
    from tests.tidal_helpers import make_settings

    dl = Downloader(db, make_settings(tmp_path))
    await _add(db, _track("manual", first_seen=utcnow() - timedelta(hours=1)))
    assert await dl.enqueue(["manual"]) == 1
    await dl.set_auto(True)
    since = await dl.auto_since()
    assert since is not None
    await _add(db, _track("fresh", first_seen=since + timedelta(seconds=1)))
    await dl.set_auto_paused(True)
    assert await dl.auto_paused() is True
    paused = await dl.auto_fetch()
    assert paused["queued"] == 0 and paused.get("skipped") == "off"
    async with db.session() as s:
        manual = (await s.scalars(select_downloads())).all()
    assert {r.source_id: r.status for r in manual} == {"manual": "queued"}
    await dl.set_auto_paused(False)
    resumed = await dl.auto_fetch()
    assert resumed["queued"] == 1


async def test_re_enabling_auto_resets_the_baseline(db: Database, tmp_path: Path) -> None:
    from tests.tidal_helpers import make_settings

    dl = Downloader(db, make_settings(tmp_path))
    await dl.set_auto(True)
    await dl.set_auto(False)
    await _add(db, _track("while-off", first_seen=utcnow()))
    await dl.set_auto(True)
    since = await dl.auto_since()
    assert since is not None
    # a track first seen while auto was off is backlog, not new
    await _add(db, _track("after-on", first_seen=since + timedelta(seconds=1)))
    result = await dl.auto_fetch()
    assert result["queued"] == 1
    async with db.session() as s:
        rows = (await s.scalars(select_downloads())).all()
    assert [r.source_id for r in rows] == ["after-on"]


async def test_auto_album_rule_queues_the_whole_album(db: Database, tmp_path: Path) -> None:
    studio = tidal_album(
        "alb",
        "Album",
        "Fake Artist",
        year="2020",
        tracks=[
            tidal_track(
                "alb-0",
                title="Song newalbum",
                artists=("Fake Artist",),
                album="Album",
                album_id="alb",
                duration_s=0,
                isrc="ALBUMISRC",
                track_number=1,
                album_total=3,
            ),
            tidal_track(
                "alb-1",
                title="Track Two",
                artists=("Fake Artist",),
                album="Album",
                album_id="alb",
                duration_s=0,
                isrc="ALBUMISRC-2",
                track_number=2,
                album_total=3,
            ),
            tidal_track(
                "alb-2",
                title="Track Three",
                artists=("Fake Artist",),
                album="Album",
                album_id="alb",
                duration_s=0,
                isrc="ALBUMISRC-3",
                track_number=3,
                album_total=3,
            ),
        ],
        track_total=3,
    )
    api = FakeApi(
        by_isrc={"ALBUMISRC": [studio.tracks[0]]},
        default_search=list(studio.tracks),
        albums={"alb": studio},
    )
    dl, fetcher, _settings = await _album_env(db, tmp_path, api=api)
    try:
        await dl.set_album_mode("whole_album")
        await dl.set_auto(True)
        since = await dl.auto_since()
        assert since is not None
        await _add(
            db,
            _track(
                "newalbum",
                first_seen=since + timedelta(seconds=1),
                isrc="ALBUMISRC",
            ),
        )
        result = await dl.auto_fetch()
        assert result["queued"] == 1
        assert result["albums"] == 1 and result["album_tracks"] == 2
        async with db.session() as s:
            rows = (await s.scalars(select_downloads())).all()
        by_id = {r.source_id: r for r in rows}
        assert set(by_id) == {"newalbum", "tidal:alb-1", "tidal:alb-2"}
        assert all(r.auto is True for r in rows)
        album_rows = [r for r in rows if r.album_group_id is not None]
        assert len(album_rows) == 2
        assert {r.album_group_id for r in album_rows} == {album_rows[0].album_group_id}
        # ask mode: auto-fetch queues only the song, never its album
        await dl.set_album_mode("ask")
        await dl.set_auto(True)
        since2 = await dl.auto_since()
        assert since2 is not None
        await _add(
            db,
            _track(
                "newalbum2",
                first_seen=since2 + timedelta(seconds=5),
                isrc="ALBUMISRC",
            ),
        )
        result2 = await dl.auto_fetch()
        assert result2["queued"] == 1 and result2["album_tracks"] == 0
    finally:
        await fetcher.close()


async def test_auto_settings_work_without_downloader(tmp_path: Path) -> None:
    from tests.test_api import make_app

    with make_app(tmp_path) as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        assert client.get("/api/auto").json()["enabled"] is False
        r = client.put(
            "/api/auto",
            json={"enabled": True, "follow_new_playlists": True, "max_per_run": 5},
            headers=headers,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["enabled"] is True and body["since"] is not None
        assert body["follow_new_playlists"] is True and body["max_per_run"] == 5
        db_path = tmp_path / "metaphora.db"
        _db(
            str(db_path),
            "INSERT INTO playlists (source_id, name, description, owner, owned_by_user, "
            "enabled, present, total, matched, skipped, status, auto_followed) "
            "VALUES ('p1', 'Mix', '', 'me', 1, 1, 1, 3, 0, 0, 'synced', 1)",
        )
        r = client.post("/api/auto/playlists/p1/unfollow", headers=headers)
        assert r.status_code == 200 and r.json()["auto_followed_playlists"] == []


async def test_auto_follow_off_and_on_with_unfollow(tmp_path: Path) -> None:
    api = FakeApi()
    client, _fake = _sql_app(tmp_path, api)
    with client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        status = client.get("/api/auto").json()
        assert status["enabled"] is False
        assert status["paused"] is False
        assert status["follow_new_playlists"] is False
        assert status["max_per_run"] == 50
        assert status["album_mode"] == "ask"
        assert status["auto_followed_playlists"] == []
        db_path = tmp_path / "metaphora.db"
        _insert_track(db_path, "t1")
        db_path_str = str(db_path)

        # enabling auto records the baseline; nothing pre-existing is queued
        r = client.put("/api/auto", json={"enabled": True, "max_per_run": 10}, headers=headers)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["enabled"] is True and body["since"] is not None
        assert body["max_per_run"] == 10
        svc = client.app.state.services
        assert await svc.downloader.auto_since() is not None
        # follow-new toggle
        r = client.put("/api/auto", json={"follow_new_playlists": True}, headers=headers)
        assert r.json()["follow_new_playlists"] is True
        # create an auto-followed playlist row and check the list + unfollow
        _db(
            db_path_str,
            "INSERT INTO playlists (source_id, name, description, owner, owned_by_user, "
            "enabled, present, total, matched, skipped, status, auto_followed) "
            "VALUES ('pl-new', 'Auto Mix', '', 'arama', 1, 1, 1, 12, 0, 0, 'synced', 1)",
        )
        status = client.get("/api/auto").json()
        assert [p["id"] for p in status["auto_followed_playlists"]] == ["pl-new"]
        assert status["auto_followed_playlists"][0]["enabled"] is True
        r = client.post("/api/auto/playlists/pl-new/unfollow", headers=headers)
        assert r.status_code == 200, r.text
        assert r.json()["auto_followed_playlists"] == []
        con = sqlite3.connect(db_path_str)
        try:
            row = con.execute(
                "SELECT enabled, auto_followed FROM playlists WHERE source_id = 'pl-new'"
            ).fetchone()
        finally:
            con.close()
        assert tuple(row) == (0, 0)
        # pause switch
        r = client.put("/api/auto", json={"paused": True}, headers=headers)
        assert r.json()["paused"] is True
        assert client.get("/api/auto").json()["paused"] is True
