"""Tidal API surface: download rows, provider settings, preview and test connection."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from metaphora.acquire.tidal import TidalResolver
from tests.test_api import make_app, setup_and_login
from tests.tidal_helpers import FakeApi, tidal_track, write_auth, write_script


def _insert_track(db_path: Path, source_id: str, **fields: object) -> None:
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "INSERT INTO tracks (source_id, title, artists, album, method, score, reason, "
            "candidates, first_seen, updated_at, isrc, duration_ms, target_id, url) "
            "VALUES (?, ?, ?, ?, 'none', 0.0, '', '[]', '2026-01-01', '2026-01-01', ?, ?, ?, ?)",
            (
                source_id,
                fields.get("title", "Fake Song"),
                '["Fake Artist"]',
                fields.get("album", "Album"),
                fields.get("isrc"),
                fields.get("duration_ms", 100),
                fields.get("target_id"),
                fields.get("url", f"https://open.spotify.com/track/{source_id}"),
            ),
        )
        con.commit()
    finally:
        con.close()


def _insert_download(db_path: Path, source_id: str, source: str, status: str = "queued") -> None:
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "INSERT INTO downloads (source_id, source, url, title, artists, quality, status, "
            "error, created_at, updated_at) VALUES (?, ?, 'u', 'Fake Song', '[\"Fake Artist\"]', "
            "'high', ?, '', '2026-01-01', '2026-01-01')",
            (source_id, source, status),
        )
        con.commit()
    finally:
        con.close()


def test_downloads_api_preview_settings_and_tidal_test(tmp_path: Path) -> None:
    tiddl = tmp_path / "tiddl"
    write_auth(tiddl, token="TOKEN-API-1", user_id="55", country="NZ")
    script = write_script(tmp_path / "tiddl-bin", "exit 0\n")
    with make_app(
        tmp_path,
        tiddl_path=tiddl,
        tiddl_bin=script,
        inbox_dir=tmp_path / "inbox",
        library_dir=tmp_path / "library",
    ) as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        svc = client.app.state.services
        fake = FakeApi(
            by_isrc={
                "SPOTIFYISRC": [
                    tidal_track("111", duration_s=0, isrc="SPOTIFYISRC"),
                    tidal_track("112", duration_s=0, isrc="SPOTIFYISRC"),
                ]
            },
            default_search=[tidal_track("222", title="Fake Song (Live)", duration_s=0)],
        )
        svc.tidal.resolver = TidalResolver(fake)  # type: ignore[union-attr]
        svc.tidal.api = fake  # type: ignore[union-attr]

        db_path = tmp_path / "metaphora.db"
        _insert_track(db_path, "t1", isrc="SPOTIFYISRC", duration_ms=100)
        _insert_track(db_path, "t2", isrc=None, duration_ms=100)
        _insert_track(db_path, "t3", isrc="SPOTIFYISRC", duration_ms=100, target_id="nd1")
        _insert_track(db_path, "t4", isrc="SPOTIFYISRC", duration_ms=100)
        _insert_download(db_path, "t4", "tidal", "queued")

        preview = client.post(
            "/api/downloads/preview",
            json={"track_ids": ["t1", "t2", "t3", "t4"]},
            headers=headers,
        )
        assert preview.status_code == 200, preview.text
        rows = {r["id"]: r for r in preview.json()}
        assert rows["t1"]["decision"] == "match"
        assert rows["t1"]["tidal"]["provider_id"] == "111"
        assert rows["t1"]["tidal"]["method"] == "isrc"
        assert rows["t1"]["tidal"]["score"] == 100.0
        assert rows["t1"]["tidal"]["label"].startswith("Fake Artist - Fake Song")
        assert rows["t2"]["decision"] == "no_match"
        assert "different version" in rows["t2"]["reason"]
        assert rows["t3"]["decision"] == "already_in_library"
        assert rows["t4"]["decision"] == "duplicate_job"
        assert "queued via tidal" in rows["t4"]["reason"]

        downloads = client.get("/api/downloads")
        assert downloads.status_code == 200
        job = next(j for j in downloads.json() if j["id"] == "t4")
        assert job["source"] == "tidal" and job["quality"] == "high"

        updated = client.put(
            "/api/downloads/settings",
            json={
                "tidal_enabled": False,
                "spotify_enabled": False,
                "tidal_quality": "max",
                "sources": ["spotify", "tidal"],
            },
            headers=headers,
        )
        assert updated.status_code == 200, updated.text
        body = updated.json()
        assert body["tidal_enabled"] is False and body["spotify_enabled"] is False
        assert body["tidal_quality"] == "max"
        assert body["sources"] == ["spotify", "tidal"]
        assert body["tidal"]["status"] == "ready"
        assert body["tidal"]["account"] == "55"
        current = client.get("/api/downloads/settings").json()
        assert current["tidal_enabled"] is False and current["sources"] == ["spotify", "tidal"]

        test = client.post("/api/downloads/tidal/test", headers=headers)
        assert test.status_code == 200, test.text
        tested = test.json()
        assert tested["ok"] is True and tested["status"] == "ready"
        assert "Connected to Tidal as user 55" in tested["detail"]
        assert "TOKEN-API-1" not in test.text
        assert "ping" in fake.calls
