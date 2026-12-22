from pathlib import Path

from fastapi.testclient import TestClient

from metaphora.api.app import create_app
from metaphora.config import Settings
from metaphora.security import totp_code


def make_app(tmp_path: Path, **overrides: object) -> TestClient:
    settings = Settings(data_dir=tmp_path, _env_file=None, **overrides)  # type: ignore[arg-type]
    return TestClient(create_app(settings))


def setup_and_login(client: TestClient, username: str = "admin") -> dict[str, object]:
    svc = client.app.state.services
    svc.auth.fail_base = 0
    token = svc.auth.setup_token
    assert token
    r = client.post(
        "/api/auth/setup",
        json={"token": token, "username": username, "password": "correct-horse-battery"},
    )
    assert r.status_code == 200, r.text
    setup = r.json()
    r = client.post(
        "/api/auth/login/totp",
        json={"code": totp_code(setup["totp_secret"])},
        headers={"X-CSRF-Token": setup["csrf_token"]},
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_app_starts_unconfigured_and_requires_setup(tmp_path: Path) -> None:
    with make_app(tmp_path) as client:
        assert client.get("/api/health").json() == {"status": "ok"}
        assert client.get("/api/status").status_code == 401
        state = client.get("/api/auth/state").json()
        assert state["needs_setup"] is True and state["authenticated"] is False
        setup_and_login(client)
        st = client.get("/api/status").json()
        assert st["source"]["configured"] is False and st["target"]["configured"] is False
        assert client.get("/api/playlists").json() == []
        assert (
            client.post("/api/sync", headers={"X-CSRF-Token": client_csrf(client)}).status_code
            == 400
        )


def client_csrf(client: TestClient) -> str:
    state = client.get("/api/auth/state").json()
    token = state["csrf_token"]
    assert isinstance(token, str)
    return token


def test_setup_login_totp_recovery_codes_csrf_and_logout(tmp_path: Path) -> None:
    with make_app(tmp_path) as client:
        svc = client.app.state.services
        svc.auth.fail_base = 0
        token = svc.auth.setup_token
        assert token

        assert (
            client.post(
                "/api/auth/setup",
                json={"token": "wrong", "username": "admin", "password": "correct-horse-battery"},
            ).status_code
            == 400
        )
        # Short passwords are refused.
        short = client.post(
            "/api/auth/setup",
            json={"token": token, "username": "admin", "password": "short"},
        )
        assert short.status_code == 400

        r = client.post(
            "/api/auth/setup",
            json={"token": token, "username": "admin", "password": "correct-horse-battery"},
        )
        assert r.status_code == 200, r.text
        setup = r.json()
        assert setup["next"] == "totp"
        assert setup["otpauth_uri"].startswith("otpauth://totp/Metaphora:admin")
        # Token is single use and setup cannot be repeated.
        again = client.post(
            "/api/auth/setup",
            json={"token": token, "username": "other", "password": "correct-horse-battery"},
        )
        assert again.status_code == 400

        # Pending session cannot use the API and can re-read the enrolment secret.
        assert client.get("/api/status").status_code == 401
        state = client.get("/api/auth/state").json()
        assert state["pending_totp"] is True and state["enrolled"] is False
        secret = client.get(
            "/api/auth/setup/totp-secret", headers={"X-CSRF-Token": setup["csrf_token"]}
        )
        assert secret.status_code == 200
        assert secret.json()["totp_secret"] == setup["totp_secret"]
        assert client.get("/api/auth/setup/totp-secret").status_code == 403

        # TOTP needs the pending CSRF token, and wrong codes are rejected.
        no_csrf = client.post(
            "/api/auth/login/totp", json={"code": totp_code(setup["totp_secret"])}
        )
        assert no_csrf.status_code == 403
        wrong = client.post(
            "/api/auth/login/totp",
            json={"code": "000000"},
            headers={"X-CSRF-Token": setup["csrf_token"]},
        )
        assert wrong.status_code == 401

        ok = client.post(
            "/api/auth/login/totp",
            json={"code": totp_code(setup["totp_secret"])},
            headers={"X-CSRF-Token": setup["csrf_token"]},
        )
        assert ok.status_code == 200, ok.text
        done = ok.json()
        assert len(done["recovery_codes"]) == 10
        assert done["recovery_codes_left"] == 10
        csrf = done["csrf_token"]
        assert client.get("/api/status").status_code == 200

        # CSRF is required on state-changing calls.
        assert client.post("/api/sync").status_code == 403
        assert client.post("/api/sync", headers={"X-CSRF-Token": csrf}).status_code == 400

        # Logout clears the cookie and the session.
        out = client.post("/api/auth/logout")
        assert out.status_code == 204
        assert client.get("/api/status").status_code == 401

        # Wrong password, then password + recovery code login.
        assert (
            client.post(
                "/api/auth/login", json={"username": "admin", "password": "nope-nope-nope"}
            ).status_code
            == 401
        )
        login = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "correct-horse-battery"},
        )
        assert login.status_code == 200, login.text
        pending = login.json()
        assert pending["next"] == "totp"
        recovery = done["recovery_codes"][0]
        second = client.post(
            "/api/auth/login/totp",
            json={"code": recovery},
            headers={"X-CSRF-Token": pending["csrf_token"]},
        )
        assert second.status_code == 200, second.text
        assert second.json()["recovery_codes_left"] == 9
        # Same recovery code cannot be reused.
        client.post("/api/auth/logout")
        login = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "correct-horse-battery"},
        )
        reuse = client.post(
            "/api/auth/login/totp",
            json={"code": recovery},
            headers={"X-CSRF-Token": login.json()["csrf_token"]},
        )
        assert reuse.status_code == 401


def test_cookie_flags_behind_proxy(tmp_path: Path) -> None:
    with make_app(tmp_path) as client:
        svc = client.app.state.services
        token = svc.auth.setup_token
        assert token
        r = client.post(
            "/api/auth/setup",
            json={"token": token, "username": "admin", "password": "correct-horse-battery"},
            headers={"X-Forwarded-Proto": "https"},
        )
        cookie = r.headers["set-cookie"]
        assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie


def test_account_password_and_totp_reset(tmp_path: Path) -> None:
    with make_app(tmp_path) as client:
        done = setup_and_login(client)
        csrf = done["csrf_token"]

        acct = client.get("/api/account").json()
        assert acct["username"] == "admin" and acct["recovery_codes_left"] == 10

        wrong = client.post(
            "/api/account/password",
            json={"current_password": "wrong-password", "new_password": "another-good-password"},
            headers={"X-CSRF-Token": csrf},
        )
        assert wrong.status_code == 400
        changed = client.post(
            "/api/account/password",
            json={
                "current_password": "correct-horse-battery",
                "new_password": "another-good-password",
            },
            headers={"X-CSRF-Token": csrf},
        )
        assert changed.status_code == 204

        reset = client.post(
            "/api/account/totp/reset",
            json={"password": "another-good-password"},
            headers={"X-CSRF-Token": csrf},
        )
        assert reset.status_code == 200, reset.text
        secret = reset.json()["totp_secret"]
        confirm = client.post(
            "/api/account/totp/confirm",
            json={"code": totp_code(secret)},
            headers={"X-CSRF-Token": csrf},
        )
        assert confirm.status_code == 200 and len(confirm.json()["recovery_codes"]) == 10

        regen = client.post(
            "/api/account/recovery-codes",
            json={"password": "another-good-password"},
            headers={"X-CSRF-Token": csrf},
        )
        assert regen.status_code == 200 and len(regen.json()["recovery_codes"]) == 10

        client.post("/api/auth/logout")
        old = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "correct-horse-battery"},
        )
        assert old.status_code == 401
        new = client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "another-good-password"},
        )
        assert new.status_code == 200


def test_settings_ui_overrides_env_and_encrypts_password(tmp_path: Path) -> None:
    with make_app(tmp_path, source="demo") as client:
        done = setup_and_login(client)
        csrf = done["csrf_token"]
        assert client.get("/api/settings").json()["navidrome_password_set"] is False
        r = client.put(
            "/api/settings",
            json={
                "spotify_client_id": "client-123",
                "navidrome_url": "http://navidrome.invalid/",
                "navidrome_user": "arama",
                "navidrome_password": "nav-password",
            },
            headers={"X-CSRF-Token": csrf},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["spotify_client_id"] == "client-123"
        assert body["navidrome_url"] == "http://navidrome.invalid"
        assert body["navidrome_user"] == "arama"
        assert body["navidrome_password_set"] is True
        assert "nav-password" not in r.text

        svc = client.app.state.services
        assert svc.settings.navidrome_url == "http://navidrome.invalid"
        assert svc.settings.navidrome_password is not None
        assert svc.source is not None and svc.target is not None
        assert svc.engine is not None

        import sqlite3

        con = sqlite3.connect(tmp_path / "metaphora.db")
        values = dict(con.execute("SELECT key, value FROM settings").fetchall())
        con.close()
        assert values["navidrome_password"] != "nav-password"
        assert "nav-password" not in values["navidrome_password"]

        # Explicit empty string clears a DB override.
        cleared = client.put(
            "/api/settings",
            json={"spotify_client_id": ""},
            headers={"X-CSRF-Token": csrf},
        )
        assert cleared.status_code == 200
        assert cleared.json()["spotify_client_id"] is None


def test_import_layout_settings_and_preview(tmp_path: Path) -> None:
    with make_app(tmp_path) as client:
        csrf = setup_and_login(client)["csrf_token"]
        headers = {"X-CSRF-Token": str(csrf)}
        assert client.get("/api/settings").json()["import_multidisc"] == "flat"

        preview = client.post(
            "/api/settings/import-preview",
            json={
                "layout": "{artist}/{album}/{trackpad}{title}{ext}",
                "multidisc": "flat",
                "subdir": "",
            },
            headers=headers,
        )
        assert preview.status_code == 200, preview.text
        assert (
            preview.json()["path"]
            == "Florence + The Machine/Beware of the Dogs/03 Beware of Dogs.flac"
        )

        subfolder = client.post(
            "/api/settings/import-preview",
            json={
                "layout": "{artist}/{album}/{trackpad}{title}{ext}",
                "multidisc": "subfolder",
                "subdir": "",
            },
            headers=headers,
        )
        assert "CD2/" in subfolder.json()["path"]

        saved = client.put(
            "/api/settings",
            json={
                "import_layout": "{artist}/{album}/{title}{ext}",
                "import_multidisc": "subfolder",
                "import_subdir": "Imported",
                "import_nd_dedup": False,
            },
            headers=headers,
        )
        assert saved.status_code == 200, saved.text
        body = saved.json()
        assert body["import_layout"] == "{artist}/{album}/{title}{ext}"
        assert body["import_multidisc"] == "subfolder"
        assert body["import_subdir"] == "Imported"
        assert body["import_nd_dedup"] is False
        svc = client.app.state.services
        assert svc.settings.import_layout == "{artist}/{album}/{title}{ext}"
        assert svc.settings.import_nd_dedup is False

        current = client.post("/api/settings/import-preview", json={}, headers=headers)
        assert current.json()["path"] == (
            "Imported/Florence + The Machine/Beware of the Dogs/CD2/Beware of Dogs.flac"
        )
        empty = client.put("/api/settings", json={"import_layout": "  "}, headers=headers)
        assert empty.status_code == 400


def test_startup_marks_interrupted_runs_failed(tmp_path: Path) -> None:
    import sqlite3

    from metaphora.db.engine import migrate

    db_path = tmp_path / "metaphora.db"
    migrate(db_path)
    con = sqlite3.connect(db_path)
    con.execute(
        "INSERT INTO runs (trigger, status, started_at, playlists, tracks, matched, created, "
        "updated, covers, errors, log) VALUES "
        "('manual', 'running', '2026-01-01 00:00:00', 0, 0, 0, 0, 0, 0, 0, '[]')"
    )
    con.commit()
    con.close()
    with make_app(tmp_path) as client:
        assert client.get("/api/health").status_code == 200
    con = sqlite3.connect(db_path)
    row = con.execute("SELECT status, error FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    con.close()
    assert row == ("failed", "interrupted by restart")


def test_blank_env_values_are_treated_as_unset(tmp_path: Path) -> None:
    settings = Settings(  # type: ignore[call-arg]
        data_dir=tmp_path,
        _env_file=None,
        spotify_client_id="",
        navidrome_url="  ",
        navidrome_user="",
        navidrome_password="",
        secret_key="",
    )
    assert settings.spotify_client_id is None
    assert settings.navidrome_url is None
    assert settings.navidrome_user is None
    assert settings.navidrome_password is None
    assert settings.secret_key is None


def test_schedule_api(tmp_path: Path) -> None:
    with make_app(
        tmp_path,
        source="demo",
        navidrome_url="http://nd.invalid",
        navidrome_user="u",
        navidrome_password="p",
        timezone="Pacific/Auckland",
    ) as client:
        csrf = setup_and_login(client)["csrf_token"]
        assert csrf
        headers = {"X-CSRF-Token": str(csrf)}
        assert client.get("/api/schedule").json()["mode"] == "interval"
        r = client.put(
            "/api/schedule", json={"mode": "daily", "times": ["3:00", "18:30"]}, headers=headers
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["times"] == ["03:00", "18:30"] and body["timezone"] == "Pacific/Auckland"
        assert body["next_run_at"]
        assert (
            client.put(
                "/api/schedule", json={"mode": "daily", "times": []}, headers=headers
            ).status_code
            == 422
        )
        assert (
            client.put("/api/schedule", json={"mode": "off"}, headers=headers).json()["next_run_at"]
            is None
        )
        assert client.get("/api/status").json()["sync"]["schedule"]["mode"] == "off"
        assert client.delete("/api/schedule", headers=headers).json()["mode"] == "interval"
