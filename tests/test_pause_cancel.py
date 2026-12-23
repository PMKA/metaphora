"""Pause reasons (manual vs rate-limit vs legacy) and cancelling queued downloads."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from metaphora.acquire.download import CANCELLED_BY_USER, Downloader
from metaphora.db.engine import Database, DbKeyValueStore
from metaphora.db.tables import Download
from tests.test_api import make_app, setup_and_login
from tests.test_matches_api import _db, _insert_download
from tests.test_tidal_downloads import add_track, make_env, row
from tests.tidal_helpers import (
    FakeApi,
    make_settings,
    make_track,
    write_auth,
    write_script,
)


def _set_kv(db_path: Path, key: str, value: str) -> None:
    _db(
        db_path,
        "INSERT INTO kv (key, value, updated_at) VALUES (?, ?, '2026-12-23 00:00:00') "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _del_kv(db_path: Path, key: str) -> None:
    _db(db_path, "DELETE FROM kv WHERE key = ?", (key,))


def _row_status(db_path: Path, source_id: str, source: str) -> tuple[str, str] | None:
    con = sqlite3.connect(db_path)
    try:
        cur = con.execute(
            "SELECT status, error FROM downloads WHERE source_id = ? AND source = ?",
            (source_id, source),
        )
        hit = cur.fetchone()
        return (hit[0], hit[1]) if hit else None
    finally:
        con.close()


async def _add_download(
    db: Database,
    source_id: str,
    source: str = "tidal",
    status: str = "queued",
    *,
    album_group_id: int | None = None,
) -> None:
    async with db.session() as s:
        s.add(
            Download(
                source_id=source_id,
                source=source,
                url="u",
                title=f"Song {source_id}",
                artists=["Fake Artist"],
                quality="high" if source == "tidal" else "flac",
                status=status,
                album_group_id=album_group_id,
            )
        )


async def test_pause_reasons_manual_rate_limit_and_legacy(db: Database, tmp_path: Path) -> None:
    dl = Downloader(db, make_settings(tmp_path))
    assert await dl.pause_state("tidal") is None

    manual = await dl.pause("tidal", 30)
    state = await dl.pause_state("tidal")
    assert state is not None
    assert state.until == manual and state.reason == "manual"

    await dl.resume("tidal")
    assert await dl.pause_state("tidal") is None

    limited = await dl._pause("tidal")
    state = await dl.pause_state("tidal")
    assert state is not None
    assert state.until == limited and state.reason == "rate_limit"

    await dl.resume("tidal")
    assert await dl.pause_state("tidal") is None

    # A legacy global pause key is its own reason, never a rate limit.
    store = DbKeyValueStore(db, prefix="dl:")
    until = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    await store.set("paused_until", until)
    state = await dl.pause_state("spotify")
    assert state is not None and state.reason == "legacy"
    assert state.until == datetime.fromisoformat(until)
    assert await dl.pause_state("tidal") is None
    await dl.resume("spotify")
    assert await dl.pause_state("spotify") is None


async def test_pause_reason_inferred_for_keys_without_a_reason(
    db: Database, tmp_path: Path
) -> None:
    dl = Downloader(db, make_settings(tmp_path))
    store = DbKeyValueStore(db, prefix="dl:")
    until = (datetime.now(UTC) + timedelta(hours=1)).isoformat()

    # Old per-source manual pause: no reason key, no streak.
    await store.set("tidal:paused_until", until)
    state = await dl.pause_state("tidal")
    assert state is not None and state.reason == "manual"

    # Old rate-limit pause left a streak behind.
    await store.set("spotify:paused_until", until)
    await store.set("spotify:pause_streak", "2")
    state = await dl.pause_state("spotify")
    assert state is not None and state.reason == "rate_limit"

    # An explicit reason wins over the streak (manual pause over a throttle).
    await dl.resume("spotify")
    await store.set("spotify:pause_streak", "2")
    await dl.pause("spotify", 30)
    state = await dl.pause_state("spotify")
    assert state is not None and state.reason == "manual"


async def test_cancel_one_queued_row_keeps_running_and_other_rows(
    db: Database, tmp_path: Path
) -> None:
    await _add_download(db, "t1", "tidal", "queued")
    await _add_download(db, "t1", "spotify", "queued")
    await _add_download(db, "t2", "tidal", "running")
    await _add_download(db, "t3", "tidal", "queued")
    dl, _settings, fetcher = await make_env(db, tmp_path, api=FakeApi())

    assert await dl.cancel_queued("t1", "tidal") == 1
    t1_tidal = await row(db, "t1", "tidal")
    assert t1_tidal is not None
    assert t1_tidal.status == "cancelled"
    assert t1_tidal.error == CANCELLED_BY_USER

    t1_spotify = await row(db, "t1", "spotify")
    assert t1_spotify is not None and t1_spotify.status == "queued"
    t2 = await row(db, "t2", "tidal")
    assert t2 is not None and t2.status == "running"
    t3 = await row(db, "t3", "tidal")
    assert t3 is not None and t3.status == "queued"

    # A settled or already cancelled row is not cancelled again.
    assert await dl.cancel_queued("t1", "tidal") == 0
    assert await dl.cancel_queued("t2", "tidal") == 0
    await fetcher.close()


async def test_cancel_queued_all_only_touches_queued_rows(db: Database, tmp_path: Path) -> None:
    await _add_download(db, "a", "tidal", "queued")
    await _add_download(db, "b", "spotify", "queued")
    await _add_download(db, "c", "tidal", "running")
    await _add_download(db, "d", "tidal", "done")
    await _add_download(db, "e", "tidal", "cancelled")
    dl, _settings, fetcher = await make_env(db, tmp_path, api=FakeApi())

    assert await dl.cancel_queued() == 2
    for sid, source, status in (
        ("a", "tidal", "cancelled"),
        ("b", "spotify", "cancelled"),
        ("c", "tidal", "running"),
        ("d", "tidal", "done"),
        ("e", "tidal", "cancelled"),
    ):
        hit = await row(db, sid, source)
        assert hit is not None, f"row {sid}/{source} was deleted"
        assert hit.status == status
    a = await row(db, "a", "tidal")
    assert a is not None and a.error == CANCELLED_BY_USER
    assert await dl.cancel_queued() == 0
    await fetcher.close()


def _login_app(tmp_path: Path) -> object:
    tiddl = tmp_path / "tiddl"
    write_auth(tiddl, token="PAUSE-SECRET-TOKEN", user_id="55", country="NZ")
    script = write_script(tmp_path / "tiddl-bin", "exit 0\n")
    return make_app(
        tmp_path,
        tiddl_path=tiddl,
        tiddl_bin=script,
        inbox_dir=tmp_path / "inbox",
        library_dir=tmp_path / "library",
        download_sources="tidal,spotify",
    )


def test_api_source_pause_reason_manual_rate_limit_and_legacy(tmp_path: Path) -> None:
    with _login_app(tmp_path) as client:  # type: ignore[attr-defined]
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        db_path = tmp_path / "metaphora.db"

        before = {s["name"]: s for s in client.get("/api/downloads/sources").json()["sources"]}
        assert before["tidal"]["pause_reason"] is None
        assert before["tidal"]["state"] == "ready"

        paused = client.post(
            "/api/downloads/pause", json={"source": "tidal", "minutes": 45}, headers=headers
        )
        assert paused.status_code == 200, paused.text
        pb = paused.json()
        assert pb["tidal_pause_reason"] == "manual"
        assert pb["spotify_pause_reason"] is None

        sources = {s["name"]: s for s in client.get("/api/downloads/sources").json()["sources"]}
        tidal = sources["tidal"]
        assert tidal["pause_reason"] == "manual"
        assert tidal["state"] == "paused"
        assert tidal["detail"].startswith("Paused by you until")
        assert tidal["ready"] is False
        assert "rate" not in tidal["detail"].lower()
        assert sources["spotify"]["pause_reason"] is None

        settings = client.get("/api/downloads/settings").json()
        assert settings["tidal"]["pause_reason"] == "manual"
        assert settings["spotify"]["pause_reason"] is None
        progress = client.get("/api/downloads/progress").json()
        assert progress["tidal_pause_reason"] == "manual"
        assert progress["spotify_pause_reason"] is None

        resumed = client.post(
            "/api/downloads/resume", json={"source": "tidal"}, headers=headers
        ).json()
        assert resumed["tidal_pause_reason"] is None
        assert resumed["tidal_paused_until"] is None
        after = {s["name"]: s for s in client.get("/api/downloads/sources").json()["sources"]}
        assert after["tidal"]["pause_reason"] is None
        assert after["tidal"]["state"] == "ready"

        # Legacy global pause key: reported as legacy, never as a rate limit.
        until = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        _set_kv(db_path, "dl:paused_until", until)
        sources = {s["name"]: s for s in client.get("/api/downloads/sources").json()["sources"]}
        spotify = sources["spotify"]
        assert spotify["pause_reason"] == "legacy"
        assert spotify["paused_until"] is not None
        assert "rate" not in (spotify["detail"] or "").lower()
        settings = client.get("/api/downloads/settings").json()
        assert settings["spotify"]["pause_reason"] == "legacy"
        _del_kv(db_path, "dl:paused_until")

        # A real throttle (pause written by the throttle back-off) stays rate-limited.
        _set_kv(db_path, "dl:tidal:paused_until", until)
        _set_kv(db_path, "dl:tidal:pause_streak", "1")
        _set_kv(db_path, "dl:tidal:pause_reason", "rate_limit")
        sources = {s["name"]: s for s in client.get("/api/downloads/sources").json()["sources"]}
        tidal = sources["tidal"]
        assert tidal["pause_reason"] == "rate_limit"
        assert tidal["state"] == "rate_limited"
        assert tidal["detail"].startswith("Rate-limited until")
        settings = client.get("/api/downloads/settings").json()
        assert settings["tidal"]["pause_reason"] == "rate_limit"


def test_api_cancel_one_queued_row_and_clear_queue(tmp_path: Path) -> None:
    with _login_app(tmp_path) as client:  # type: ignore[attr-defined]
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        # Stop the background worker before seeding queued rows: it polls every
        # 250 ms and would claim (and finish) a queued row before the cancel
        # requests run, making the expected counts timing-dependent.
        svc = client.app.state.services
        assert client.portal is not None
        client.portal.call(svc.downloader.stop)
        db_path = tmp_path / "metaphora.db"
        _insert_download(db_path, "t1", source="tidal", status="queued")
        _insert_download(db_path, "t1", source="spotify", status="queued")
        _insert_download(db_path, "t2", source="tidal", status="running")
        _insert_download(db_path, "t3", source="tidal", status="queued")
        _insert_download(db_path, "t4", source="tidal", status="done")

        assert client.post("/api/downloads/t1/cancel", json={"source": "tidal"}).status_code == 403
        one = client.post("/api/downloads/t1/cancel", json={"source": "tidal"}, headers=headers)
        assert one.status_code == 200, one.text
        assert one.json() == {"cancelled": 1}
        assert _row_status(db_path, "t1", "tidal") == ("cancelled", CANCELLED_BY_USER)
        assert _row_status(db_path, "t1", "spotify") == ("queued", "")
        assert _row_status(db_path, "t2", "tidal") == ("running", "")

        # The same row cannot be cancelled twice, and a running row is refused.
        again = client.post("/api/downloads/t1/cancel", json={"source": "tidal"}, headers=headers)
        assert again.status_code == 404
        running = client.post("/api/downloads/t2/cancel", json={"source": "tidal"}, headers=headers)
        assert running.status_code == 404
        assert _row_status(db_path, "t2", "tidal") == ("running", "")

        cleared = client.post("/api/downloads/cancel-queued", headers=headers)
        assert cleared.status_code == 200, cleared.text
        assert cleared.json() == {"cancelled": 2}
        assert _row_status(db_path, "t1", "spotify") == ("cancelled", CANCELLED_BY_USER)
        assert _row_status(db_path, "t3", "tidal") == ("cancelled", CANCELLED_BY_USER)
        assert _row_status(db_path, "t2", "tidal") == ("running", "")
        assert _row_status(db_path, "t4", "tidal") == ("done", "")

        nothing = client.post("/api/downloads/cancel-queued", headers=headers)
        assert nothing.status_code == 200 and nothing.json() == {"cancelled": 0}

        # Rows are kept for audit, not deleted.
        jobs = client.get("/api/downloads").json()
        assert len(jobs) == 5
        by_key = {(j["id"], j["source"]): j for j in jobs}
        assert by_key[("t1", "tidal")]["status"] == "cancelled"
        assert by_key[("t1", "tidal")]["error"] == CANCELLED_BY_USER


async def test_a_cancelled_row_can_be_requeued_with_retry(db: Database, tmp_path: Path) -> None:
    await add_track(db, make_track("r1", isrc=None, duration_ms=100))
    await _add_download(db, "r1", "tidal", "queued")
    dl, _settings, fetcher = await make_env(db, tmp_path, api=FakeApi())
    assert await dl.cancel_queued("r1", "tidal") == 1
    cancelled = await row(db, "r1", "tidal")
    assert cancelled is not None and cancelled.status == "cancelled"
    assert await dl.enqueue(["r1"], retry=True, retry_source="tidal") == 1
    again = await row(db, "r1", "tidal")
    assert again is not None and again.status == "queued" and again.error == ""
    await fetcher.close()


async def test_cancel_album_child_does_not_touch_sibling_jobs(db: Database, tmp_path: Path) -> None:
    from metaphora.db.tables import AlbumGroup

    async with db.session() as s:
        group = AlbumGroup(tidal_album_id="77", title="Album", artist="Fake Artist", track_total=3)
        s.add(group)
        await s.flush()
        gid = group.id
    await _add_download(db, "tidal:1", "tidal", "queued", album_group_id=gid)
    await _add_download(db, "tidal:2", "tidal", "queued", album_group_id=gid)
    await add_track(db, make_track("x", isrc=None, duration_ms=100))
    dl, _settings, fetcher = await make_env(db, tmp_path, api=FakeApi())
    assert await dl.cancel_queued("tidal:1", "tidal") == 1
    child = await row(db, "tidal:1", "tidal")
    sibling = await row(db, "tidal:2", "tidal")
    assert child is not None and child.status == "cancelled"
    assert sibling is not None and sibling.status == "queued"
    await fetcher.close()
