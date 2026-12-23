"""Matches review API, background resolve, queueing and batch download progress."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from metaphora.acquire.resolve_store import RESOLVER_VERSION
from metaphora.acquire.tidal import TidalResolver
from tests.test_api import make_app, setup_and_login
from tests.tidal_helpers import FakeApi, tidal_track, write_auth, write_script

MIB = 1_048_576


def _db(db_path: Path, sql: str, params: tuple[object, ...] = ()) -> None:
    con = sqlite3.connect(db_path)
    try:
        con.execute(sql, params)
        con.commit()
    finally:
        con.close()


def _insert_playlist(db_path: Path, playlist_id: str, name: str | None = None) -> None:
    _db(
        db_path,
        "INSERT INTO playlists (source_id, name, description, owner, owned_by_user, enabled, "
        "present, total, matched, skipped, status) VALUES (?, ?, '', '', 1, 1, 1, 0, 0, 0, 'ok')",
        (playlist_id, name or playlist_id),
    )


def _add_to_playlist(db_path: Path, playlist_id: str, track_id: str, position: int = 0) -> None:
    _db(
        db_path,
        "INSERT INTO playlist_tracks (playlist_id, position, track_id) VALUES (?, ?, ?)",
        (playlist_id, position, track_id),
    )


def _insert_track(db_path: Path, source_id: str, **fields: object) -> None:
    _db(
        db_path,
        "INSERT INTO tracks (source_id, title, artists, album, method, score, reason, "
        "candidates, first_seen, updated_at, isrc, duration_ms, target_id, url) "
        "VALUES (?, ?, ?, ?, 'none', 0.0, '', '[]', '2026-01-01', '2026-01-01', ?, ?, ?, ?)",
        (
            source_id,
            fields.get("title", f"Song {source_id}"),
            json.dumps(["Fake Artist"]),
            fields.get("album", "Album"),
            fields.get("isrc"),
            fields.get("duration_ms", 200_000),
            fields.get("target_id"),
            fields.get("url", f"https://open.spotify.com/track/{source_id}"),
        ),
    )


def _insert_resolution(
    db_path: Path,
    source_id: str,
    *,
    decision: str = "match",
    method: str = "",
    score: float | None = None,
    reason: str = "",
    tidal_id: str | None = None,
    tidal_title: str | None = None,
    tidal_artist: str | None = None,
    tidal_duration_s: int | None = None,
    ignored: bool = False,
    version: int = RESOLVER_VERSION,
    resolved_at: datetime | None = None,
) -> None:
    at = (resolved_at or datetime.now(UTC)).astimezone(UTC).replace(tzinfo=None)
    _db(
        db_path,
        "INSERT INTO resolve_results (source_id, decision, method, score, reason, tidal_id, "
        "tidal_title, tidal_artist, tidal_duration_s, tidal_isrc, resolver_version, "
        "resolved_at, ignored) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)",
        (
            source_id,
            decision,
            method,
            score,
            reason,
            tidal_id,
            tidal_title,
            tidal_artist,
            tidal_duration_s,
            version,
            at.strftime("%Y-%m-%d %H:%M:%S.%f"),
            int(ignored),
        ),
    )


def _insert_download(
    db_path: Path,
    source_id: str,
    *,
    source: str = "tidal",
    status: str = "queued",
    provider_id: str | None = None,
    error: str = "",
    bytes_done: int | None = None,
    updated_at: datetime | None = None,
    title: str | None = None,
) -> None:
    at = (updated_at or datetime.now(UTC)).astimezone(UTC).replace(tzinfo=None)
    stamp = at.strftime("%Y-%m-%d %H:%M:%S.%f")
    _db(
        db_path,
        "INSERT INTO downloads (source_id, source, url, title, artists, quality, status, "
        "error, created_at, updated_at, provider_id, bytes_done) "
        "VALUES (?, ?, 'u', ?, '[\"Fake Artist\"]', 'high', ?, ?, ?, ?, ?, ?)",
        (
            source_id,
            source,
            title or f"Song {source_id}",
            status,
            error,
            stamp,
            stamp,
            provider_id,
            bytes_done,
        ),
    )


def _app(tmp_path: Path, *, fake: FakeApi | None = None, tiddl_body: str = "exit 0\n") -> object:
    tiddl = tmp_path / "tiddl"
    write_auth(tiddl, token="TOKEN-API-2", user_id="55", country="NZ")
    script = write_script(tmp_path / "tiddl-bin", tiddl_body)
    return make_app(
        tmp_path,
        tiddl_path=tiddl,
        tiddl_bin=script,
        inbox_dir=tmp_path / "inbox",
        library_dir=tmp_path / "library",
        download_gap_seconds=0,
        tidal_gap_seconds=0,
    )


def test_preview_writes_resolve_store_and_matches_api_lists_filters(tmp_path: Path) -> None:
    with _app(tmp_path) as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        svc = client.app.state.services
        fake = FakeApi(
            by_isrc={
                "SPOTIFYISRC": [
                    tidal_track("111", title="Alpha", duration_s=200, isrc="SPOTIFYISRC")
                ]
            },
            default_search=[tidal_track("222", title="Fake Song (Live)", duration_s=200)],
        )
        svc.tidal.resolver = TidalResolver(fake)
        svc.tidal.api = fake

        db_path = tmp_path / "metaphora.db"
        _insert_playlist(db_path, "p1", "Faves")
        _insert_playlist(db_path, "p2", "Other")
        _insert_track(db_path, "t1", title="Alpha", isrc="SPOTIFYISRC", duration_ms=200_000)
        _insert_track(db_path, "t2", title="Fake Song", isrc=None, duration_ms=200_000)
        _insert_track(db_path, "t3", title="In library", target_id="nd1")
        _insert_track(db_path, "t4", title="Queued")
        _add_to_playlist(db_path, "p1", "t1", 0)
        _add_to_playlist(db_path, "p2", "t2", 0)
        _insert_resolution(db_path, "t3", tidal_id="999", tidal_title="x")
        # "running", not "queued": the live worker never picks a running job up again, so t4
        # stays a stable duplicate_job (the worker would otherwise resolve it and add a row).
        _insert_download(db_path, "t4", status="running", provider_id="444")

        preview = client.post(
            "/api/downloads/preview",
            json={"track_ids": ["t1", "t2", "t3", "t4"]},
            headers=headers,
        )
        assert preview.status_code == 200, preview.text
        # The app's worker is live: it would resolve a "queued" t4 at any moment and add a
        # resolve_results row, racing the assertions below. Give it time to prove t4 is left alone.
        time.sleep(0.5)

        con = sqlite3.connect(db_path)
        try:
            rows = {
                r[0]: r
                for r in con.execute(
                    "SELECT source_id, decision, method, score, reason, tidal_id, tidal_title, "
                    "tidal_artist, tidal_duration_s, resolver_version, resolved_at, ignored "
                    "FROM resolve_results WHERE source_id != 't3'"
                )
            }
        finally:
            con.close()
        assert set(rows) == {"t1", "t2"}
        t1 = rows["t1"]
        assert t1[1] == "match" and t1[2] == "isrc" and t1[3] == 100.0
        assert t1[5] == "111" and t1[8] == 200
        assert t1[9] == RESOLVER_VERSION and t1[10] and t1[11] == 0
        t2 = rows["t2"]
        assert t2[1] == "refuse" and "different version" in t2[4] and t2[5] is None

        listing = client.get("/api/matches")
        assert listing.status_code == 200, listing.text
        body = {r["id"]: r for r in listing.json()}
        assert set(body) == {"t1", "t2", "t3"}  # t3 was pre-seeded, t4 was never resolved
        m1 = body["t1"]
        assert m1["title"] == "Alpha" and m1["artists"] == ["Fake Artist"]
        assert m1["duration_ms"] == 200_000
        assert m1["playlists"] == ["Faves"]
        assert m1["decision"] == "match" and m1["method"] == "isrc" and m1["score"] == 100.0
        assert m1["tidal_id"] == "111"
        assert m1["tidal_title"] == "Alpha" and m1["tidal_artist"] == "Fake Artist"
        assert m1["tidal_duration_s"] == 200
        assert m1["reason_key"] == "" and m1["reason_label"] == ""
        assert m1["resolver_version"] == RESOLVER_VERSION and m1["resolved_at"]
        assert m1["ignored"] is False
        assert m1["in_library"] is False
        assert m1["job_status"] is None
        m2 = body["t2"]
        assert m2["decision"] == "refuse"
        assert m2["reason_key"] == "different version"
        assert m2["reason_label"] == "Closest match is a different version"
        assert m2["tidal_id"] is None
        assert m2["playlists"] == ["Other"]
        assert body["t3"]["in_library"] is True
        assert body["t3"]["playlists"] == []

        assert [r["id"] for r in client.get("/api/matches?decision=refuse").json()] == ["t2"]
        assert [r["id"] for r in client.get("/api/matches?method=isrc").json()] == ["t1"]
        assert [r["id"] for r in client.get("/api/matches?reason=different%20version").json()] == [
            "t2"
        ]
        assert [r["id"] for r in client.get("/api/matches?playlist=Faves").json()] == ["t1"]
        assert client.get("/api/matches?playlist=Other").json()[0]["id"] == "t2"
        assert client.get("/api/matches?decision=refuse&playlist=Faves").json() == []


def test_matches_skip_queue_guards_and_unqueue(tmp_path: Path) -> None:
    with _app(tmp_path, tiddl_body="sleep 5\n") as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        db_path = tmp_path / "metaphora.db"
        _insert_playlist(db_path, "p1", "Faves")
        for sid in ("m1", "m2", "m3", "m4", "m5", "m6", "m7"):
            _insert_track(db_path, sid, isrc="SPOTIFYISRC")
            _add_to_playlist(db_path, "p1", sid, int(sid[1:]))
        _db(db_path, "UPDATE tracks SET target_id = 'nd1' WHERE source_id = 'm4'")
        for sid, tidal_id in (("m1", "111"), ("m2", "222"), ("m3", "111"), ("m4", "444")):
            _insert_resolution(
                db_path,
                sid,
                method="isrc",
                score=100.0,
                tidal_id=tidal_id,
                tidal_title=f"Tidal {tidal_id}",
                tidal_artist="Fake Artist",
                tidal_duration_s=200,
            )
        _insert_resolution(db_path, "m5", decision="refuse", reason="different length")
        _insert_resolution(db_path, "m6", method="exact", tidal_id="666")
        _insert_resolution(db_path, "m7", method="exact", tidal_id="777", ignored=True)
        _insert_download(db_path, "m6", status="queued", provider_id="666")

        queued = client.post("/api/matches/queue", json={}, headers=headers)
        assert queued.status_code == 200, queued.text
        body = queued.json()
        assert body["queued"] == 2, body
        assert body["skipped_same_tidal"] == 1
        assert body["skipped_in_library"] == 1
        assert body["skipped_already_queued"] == 1
        assert body["skipped_ignored"] == 1
        assert body["skipped_not_match"] == 1
        assert body["skipped_other"] == 0
        con = sqlite3.connect(db_path)
        try:
            jobs = [
                r
                for r in con.execute(
                    "SELECT source_id, source, status, provider_id FROM downloads "
                    "WHERE source_id IN ('m1','m2','m3')"
                )
            ]
        finally:
            con.close()
        assert sorted(j[0] for j in jobs) == ["m1", "m2"]
        assert all(j[1] == "tidal" for j in jobs)

        listing = {r["id"]: r for r in client.get("/api/matches").json()}
        assert listing["m1"]["job_status"] in ("queued", "running")
        assert listing["m7"]["ignored"] is True

        # Unskip m7 and queue just it.
        patched = client.patch("/api/matches/m7", json={"ignored": False}, headers=headers)
        assert patched.status_code == 204, patched.text
        assert (
            client.patch("/api/matches/nope", json={"ignored": True}, headers=headers).status_code
            == 404
        )
        only_m7 = client.post("/api/matches/queue", json={"track_ids": ["m7"]}, headers=headers)
        assert only_m7.status_code == 200, only_m7.text
        assert only_m7.json()["queued"] == 1

        # Skip m1: it is listed as ignored and nothing is queued for it again.
        assert (
            client.patch("/api/matches/m1", json={"ignored": True}, headers=headers).status_code
            == 204
        )
        skipped = client.post("/api/matches/queue", json={"track_ids": ["m1"]}, headers=headers)
        assert skipped.json()["queued"] == 0
        assert skipped.json()["skipped_ignored"] == 1

        # Unqueue removes the queued download row for a track, but never a running one.
        client.post("/api/downloads/pause", json={"source": "all", "minutes": 60}, headers=headers)
        _db(db_path, "UPDATE downloads SET status = 'running' WHERE source_id = 'm7'")
        busy = client.post("/api/matches/m7/unqueue", headers=headers)
        assert busy.status_code == 409, busy.text
        con = sqlite3.connect(db_path)
        try:
            assert (
                con.execute("SELECT count(*) FROM downloads WHERE source_id = 'm7'").fetchone()[0]
                == 1
            )
        finally:
            con.close()
        _db(db_path, "UPDATE downloads SET status = 'queued' WHERE source_id = 'm7'")
        unqueued = client.post("/api/matches/m7/unqueue", headers=headers)
        assert unqueued.status_code == 200, unqueued.text
        removed = unqueued.json()["removed"]
        assert removed >= 1
        con = sqlite3.connect(db_path)
        try:
            left = con.execute(
                "SELECT count(*) FROM downloads WHERE source_id = 'm7' "
                "AND status IN ('queued','running')"
            ).fetchone()[0]
        finally:
            con.close()
        assert left == 0
        assert client.post("/api/matches/nope/unqueue", headers=headers).status_code == 404


def test_resolve_background_run_status_and_matches_reload(tmp_path: Path) -> None:
    with _app(tmp_path) as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        svc = client.app.state.services
        fake = FakeApi(
            by_isrc={"SPOTIFYISRC": [tidal_track("111", duration_s=200, isrc="SPOTIFYISRC")]}
        )
        svc.tidal.resolver = TidalResolver(fake)
        svc.tidal.api = fake
        assert svc.resolve_runner is not None
        svc.resolve_runner.gap_seconds = 0

        db_path = tmp_path / "metaphora.db"
        _insert_playlist(db_path, "p1")
        _insert_track(db_path, "r1", title="Fake Song", isrc="SPOTIFYISRC")
        _insert_track(db_path, "r2", title="Fake Song", isrc="SPOTIFYISRC")
        _add_to_playlist(db_path, "p1", "r1", 0)
        _add_to_playlist(db_path, "p1", "r2", 1)

        started = client.post("/api/resolve", json={}, headers=headers)
        assert started.status_code == 202, started.text
        assert started.json() == {"started": True}
        deadline = time.monotonic() + 10
        status: dict[str, object] = {}
        while time.monotonic() < deadline:
            status = client.get("/api/resolve/status").json()
            if status["running"] is False and status["done"] == 2:
                break
            time.sleep(0.05)
        assert status["running"] is False, status
        assert status["total"] == 2 and status["done"] == 2 and status["errors"] == 0, status
        assert status["last_error"] == ""
        assert status["started_at"] and status["finished_at"]

        rows = {r["id"]: r for r in client.get("/api/matches").json()}
        assert set(rows) == {"r1", "r2"}
        assert rows["r1"]["decision"] == "match" and rows["r1"]["tidal_id"] == "111"

        # Re-run: rows are current, so nothing is resolved again.
        calls_before = len(fake.calls)
        again = client.post("/api/resolve", json={}, headers=headers)
        assert again.status_code == 202
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status = client.get("/api/resolve/status").json()
            if status["running"] is False and status["started_at"] != rows["r1"]["resolved_at"]:
                break
            time.sleep(0.05)
        # Wait until the second run finished, then check nothing hit the API.
        for _ in range(100):
            status = client.get("/api/resolve/status").json()
            if not status["running"]:
                break
            time.sleep(0.05)
        assert status["total"] == 0 and status["done"] == 0
        assert len(fake.calls) == calls_before


def test_download_progress_counts_rate_eta_size_and_pause(tmp_path: Path) -> None:
    with _app(tmp_path, tiddl_body="sleep 5\n") as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        db_path = tmp_path / "metaphora.db"
        now = datetime.now(UTC)
        _insert_playlist(db_path, "p1")
        for sid in ("d1", "d2", "d3", "d4", "d5", "d6", "d7"):
            _insert_track(db_path, sid)
        _insert_download(db_path, "d1", status="done", bytes_done=25 * MIB, updated_at=now)
        _insert_download(db_path, "d2", status="done", bytes_done=25 * MIB, updated_at=now)
        _insert_download(
            db_path, "d3", status="done", bytes_done=25 * MIB, updated_at=now - timedelta(hours=3)
        )
        _insert_download(db_path, "d4", status="queued", updated_at=now)
        _insert_download(db_path, "d5", status="running", updated_at=now)
        _insert_download(
            db_path,
            "d6",
            status="failed",
            error="tiddl exploded",
            updated_at=now - timedelta(minutes=1),
        )
        _insert_download(
            db_path,
            "d7",
            status="no_match",
            error="Tidal: different length",
            updated_at=now - timedelta(minutes=5),
        )

        progress = client.get("/api/downloads/progress")
        assert progress.status_code == 200, progress.text
        body = progress.json()
        assert body["queued"] == 1 and body["running"] == 1
        assert body["done"] == 3 and body["failed"] == 1 and body["refused"] == 1
        assert body["skipped"] == 0 and body["total"] == 7
        assert body["done_last_hour"] == 2
        assert body["per_hour"] == 2.0
        assert body["eta_hours"] == 1.0
        assert body["bytes_done_total"] == 75 * MIB
        assert round(body["avg_mb_per_track"], 2) == 25.0
        assert body["est_remaining_gb"] is not None
        assert round(body["est_remaining_gb"], 3) == round(50 / 1024, 3)
        assert body["last_error"] == "tiddl exploded"
        assert body["last_error_title"] == "Song d6"
        assert body["last_error_at"] is not None
        assert body["paused"] is False
        assert body["tidal_paused_until"] is None

        paused = client.post(
            "/api/downloads/pause", json={"source": "tidal", "minutes": 45}, headers=headers
        )
        assert paused.status_code == 200, paused.text
        pb = paused.json()
        assert pb["tidal_paused_until"] is not None and pb["spotify_paused_until"] is None
        again = client.get("/api/downloads/progress").json()
        assert again["paused"] is True
        assert again["tidal_paused_until"] == pb["tidal_paused_until"]

        paused_all = client.post(
            "/api/downloads/pause", json={"source": "all", "minutes": 15}, headers=headers
        )
        assert paused_all.json()["spotify_paused_until"] is not None

        resumed = client.post("/api/downloads/resume", json={"source": "all"}, headers=headers)
        assert resumed.status_code == 200, resumed.text
        rb = resumed.json()
        assert rb["tidal_paused_until"] is None and rb["spotify_paused_until"] is None
        assert client.get("/api/downloads/progress").json()["paused"] is False


def test_queue_downloads_reports_pause_reason(tmp_path: Path) -> None:
    with _app(tmp_path, tiddl_body="sleep 5\n") as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        db_path = tmp_path / "metaphora.db"
        _insert_track(db_path, "q1", title="Paused Song")
        single = client.put("/api/downloads/settings", json={"mode": "single"}, headers=headers)
        assert single.status_code == 200, single.text
        assert single.json()["source_list"][0]["name"] == "tidal"
        paused = client.post(
            "/api/downloads/pause", json={"source": "tidal", "minutes": 60}, headers=headers
        )
        assert paused.status_code == 200, paused.text
        until = paused.json()["tidal_paused_until"]
        assert until is not None

        res = client.post("/api/downloads", json={"track_ids": ["q1"]}, headers=headers)
        assert res.status_code == 202, res.text
        body = res.json()
        assert body["queued"] == 0
        assert body["reason"] == "paused"
        assert body["paused_until"] == until
        assert body["paused_sources"] == ["tidal"]
        assert client.get("/api/downloads").json() == []

        # Once the source is usable again the pause reason is gone.
        resumed = client.post("/api/downloads/resume", json={"source": "tidal"}, headers=headers)
        assert resumed.status_code == 200, resumed.text
        again = client.post("/api/downloads", json={"track_ids": ["q1"]}, headers=headers)
        assert again.status_code == 202, again.text
        b2 = again.json()
        assert b2["queued"] == 1 and b2["reason"] == ""
        assert b2["paused_until"] is None and b2["paused_sources"] == []

        # Nothing new to queue while a source is ready: no pause/no-source reason.
        dup = client.post("/api/downloads", json={"track_ids": ["q1"]}, headers=headers)
        assert dup.status_code == 202, dup.text
        assert dup.json()["queued"] == 0 and dup.json()["reason"] == ""


def test_queue_downloads_reports_every_paused_source(tmp_path: Path) -> None:
    with _app(tmp_path, tiddl_body="sleep 5\n") as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        db_path = tmp_path / "metaphora.db"
        _insert_track(db_path, "q2")
        paused = client.post(
            "/api/downloads/pause", json={"source": "all", "minutes": 30}, headers=headers
        )
        assert paused.status_code == 200, paused.text
        pb = paused.json()
        res = client.post("/api/downloads", json={"track_ids": ["q2"]}, headers=headers)
        assert res.status_code == 202, res.text
        body = res.json()
        assert body["queued"] == 0 and body["reason"] == "paused"
        assert body["paused_sources"] == ["tidal", "spotify"]
        assert body["paused_until"] == max(pb["tidal_paused_until"], pb["spotify_paused_until"])


def test_queue_downloads_reports_no_source_ready_when_not_paused(tmp_path: Path) -> None:
    with make_app(
        tmp_path,
        tiddl_path=tmp_path / "missing-tiddl",
        tiddl_bin=tmp_path / "missing-tiddl-bin",
        spotify_download_enabled=False,
        inbox_dir=tmp_path / "inbox",
        library_dir=tmp_path / "library",
    ) as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        db_path = tmp_path / "metaphora.db"
        _insert_track(db_path, "q3")
        res = client.post("/api/downloads", json={"track_ids": ["q3"]}, headers=headers)
        assert res.status_code == 202, res.text
        body = res.json()
        assert body["queued"] == 0
        assert body["reason"] == "no_source_ready"
        assert body["paused_until"] is None and body["paused_sources"] == []


def test_queue_downloads_keeps_fallback_when_one_source_is_paused(tmp_path: Path) -> None:
    tiddl = tmp_path / "tiddl"
    write_auth(tiddl, token="TOKEN-API-3", user_id="55", country="NZ")
    script = write_script(tmp_path / "tiddl-bin", "sleep 5\n")
    with make_app(
        tmp_path,
        tiddl_path=tiddl,
        tiddl_bin=script,
        download_bin=tmp_path / "missing-spotify-bin",
        inbox_dir=tmp_path / "inbox",
        library_dir=tmp_path / "library",
        download_gap_seconds=0,
        tidal_gap_seconds=0,
    ) as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        db_path = tmp_path / "metaphora.db"
        _insert_track(db_path, "q4")
        paused = client.post(
            "/api/downloads/pause", json={"source": "tidal", "minutes": 60}, headers=headers
        )
        assert paused.status_code == 200, paused.text
        res = client.post("/api/downloads", json={"track_ids": ["q4"]}, headers=headers)
        assert res.status_code == 202, res.text
        body = res.json()
        # Spotify is still an eligible fallback, so nothing is reported as paused.
        assert body["queued"] == 1, body
        assert body["reason"] == ""
        assert body["paused_until"] is None and body["paused_sources"] == []
        jobs = client.get("/api/downloads").json()
        assert [(j["id"], j["source"]) for j in jobs] == [("q4", "spotify")]
