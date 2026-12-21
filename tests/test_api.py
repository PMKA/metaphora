from pathlib import Path

from fastapi.testclient import TestClient

from metaphora.api.app import create_app
from metaphora.config import Settings


def test_app_starts_unconfigured_and_reports_status(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, _env_file=None)  # type: ignore[call-arg]
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/health").json() == {"status": "ok"}
        st = client.get("/api/status").json()
        assert st["source"]["configured"] is False and st["target"]["configured"] is False
        assert client.get("/api/playlists").json() == []
        assert client.post("/api/sync").status_code == 400


def test_password_protects_api(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path, ui_password="s3cret", _env_file=None)  # type: ignore[call-arg]
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/status").status_code == 401
        assert client.get("/api/status", auth=("metaphora", "s3cret")).status_code == 200


def test_schedule_api(tmp_path: Path) -> None:
    settings = Settings(  # type: ignore[call-arg]
        data_dir=tmp_path,
        _env_file=None,
        source="demo",
        navidrome_url="http://nd.invalid",
        navidrome_user="u",
        navidrome_password="p",
        timezone="Pacific/Auckland",
    )
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/schedule").json()["mode"] == "interval"
        r = client.put("/api/schedule", json={"mode": "daily", "times": ["3:00", "18:30"]})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["times"] == ["03:00", "18:30"] and body["timezone"] == "Pacific/Auckland"
        assert body["next_run_at"]
        assert client.put("/api/schedule", json={"mode": "daily", "times": []}).status_code == 422
        assert client.put("/api/schedule", json={"mode": "off"}).json()["next_run_at"] is None
        assert client.get("/api/status").json()["sync"]["schedule"]["mode"] == "off"
        assert client.delete("/api/schedule").json()["mode"] == "interval"
