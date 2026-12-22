"""Tidal auth.json handling, Setup status and no token leaks."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx
import pytest

from metaphora.acquire.tidal import TidalAuth, TidalFetcher
from tests.test_api import make_app, setup_and_login
from tests.tidal_helpers import make_settings, write_auth, write_script


def test_auth_missing_file_is_not_signed_in(tmp_path: Path) -> None:
    auth = TidalAuth(tmp_path / "tiddl")
    state = auth.state()
    assert state.status == "not_signed_in" and state.session is None
    assert "tiddl auth login" in state.detail


def test_auth_bad_json_is_not_signed_in(tmp_path: Path) -> None:
    tiddl = tmp_path / "tiddl"
    tiddl.mkdir()
    (tiddl / "auth.json").write_text("{not json", encoding="utf-8")
    state = TidalAuth(tiddl).state()
    assert state.status == "not_signed_in"


def test_auth_signed_in_and_expired(tmp_path: Path) -> None:
    tiddl = tmp_path / "tiddl"
    write_auth(tiddl, token="TOK-1", user_id="99", country="NZ")
    auth = TidalAuth(tiddl)
    state = auth.state()
    assert state.status == "signed_in" and state.session is not None
    assert state.session.user_id == "99"
    assert auth.country() == "NZ"

    write_auth(tiddl, token="TOK-2", expires_at=1)
    (tiddl / "auth.json").write_text(
        json.dumps(
            {
                "token": "TOK-2",
                "refresh_token": "R",
                "expires_at": 1,
                "user_id": "99",
                "country_code": "NZ",
            }
        ),
        encoding="utf-8",
    )
    auth2 = TidalAuth(tiddl)
    state2 = auth2.state()
    assert state2.status == "expired" and state2.session is not None
    assert "tiddl auth login" in state2.detail


def test_auth_reloads_when_file_changes(tmp_path: Path) -> None:
    tiddl = tmp_path / "tiddl"
    write_auth(tiddl, token="TOKEN-ONE")
    auth = TidalAuth(tiddl)
    assert auth.session() is not None and auth.session().token == "TOKEN-ONE"  # type: ignore[union-attr]
    write_auth(tiddl, token="TOKEN-TWO-LONGER")
    session = auth.session()
    assert session is not None and session.token == "TOKEN-TWO-LONGER"


async def test_fetcher_status_states(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    tiddl = tmp_path / "tiddl"
    settings = make_settings(tmp_path, tiddl_path=tiddl, tiddl_bin=tmp_path / "missing-tiddl")
    fetcher = TidalFetcher(settings)
    caplog.set_level(logging.DEBUG)
    missing = await fetcher.status()
    assert missing.status == "missing_binary" and not missing.configured
    await fetcher.close()

    script = write_script(tmp_path / "tiddl-bin", "exit 0\n")
    settings2 = make_settings(tmp_path, tiddl_path=tiddl, tiddl_bin=script)
    fetcher2 = TidalFetcher(settings2)
    unsigned = await fetcher2.status()
    assert unsigned.status == "not_signed_in" and not unsigned.configured
    assert "Sign in to Tidal" in unsigned.detail
    await fetcher2.close()

    write_auth(tiddl, token="SECRET-TOKEN-ABC", user_id="777", country="NZ")
    fetcher3 = TidalFetcher(settings2)
    ready = await fetcher3.status()
    assert ready.status == "ready" and ready.signed_in and ready.configured
    assert ready.account == "777" and ready.country == "NZ"
    assert "SECRET-TOKEN-ABC" not in caplog.text
    await fetcher3.close()

    (tiddl / "auth.json").write_text(
        json.dumps(
            {
                "token": "SECRET-TOKEN-ABC",
                "refresh_token": "R",
                "expires_at": 1,
                "user_id": "777",
                "country_code": "NZ",
            }
        ),
        encoding="utf-8",
    )
    fetcher4 = TidalFetcher(settings2)
    expired = await fetcher4.status()
    assert expired.status == "expired" and expired.expired and not expired.signed_in
    assert "Session expired" in expired.detail and "sign in to Tidal" in expired.detail
    assert "SECRET-TOKEN-ABC" not in caplog.text
    await fetcher4.close()


async def test_test_connection_refreshes_and_pings(tmp_path: Path) -> None:
    tiddl = tmp_path / "tiddl"
    tiddl.mkdir()
    (tiddl / "auth.json").write_text(
        json.dumps(
            {
                "token": "OLD",
                "refresh_token": "R",
                "expires_at": 1,
                "user_id": "42",
                "country_code": "NZ",
            }
        ),
        encoding="utf-8",
    )
    script = write_script(
        tmp_path / "tiddl-bin",
        'printf \'{"token":"NEW","refresh_token":"R2","expires_at":%s,'
        '"user_id":"42","country_code":"NZ"}\' "$(( $(date +%s) + 3600 ))" '
        '> "$TIDDL_PATH/auth.json"\n',
    )
    settings = make_settings(tmp_path, tiddl_path=tiddl, tiddl_bin=script)
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"tracks": {"items": []}})
        )
    )
    fetcher = TidalFetcher(settings, http=http)
    ok, status, detail = await fetcher.test_connection()
    assert ok and status.status == "ready" and status.account == "42"
    assert "Connected to Tidal" in detail
    await fetcher.close()


def test_api_settings_expose_status_not_token(tmp_path: Path) -> None:
    tiddl = tmp_path / "tiddl"
    write_auth(tiddl, token="NEVER-SHOW-THIS-TOKEN", user_id="55", country="NZ")
    script = write_script(tmp_path / "tiddl-bin", "exit 0\n")
    with make_app(tmp_path, tiddl_path=tiddl, tiddl_bin=script) as client:
        setup_and_login(client)
        settings = client.get("/api/settings")
        assert settings.status_code == 200
        body = settings.json()
        assert body["tidal_signed_in"] is True
        assert body["tidal_account"] == "55"
        assert body["tidal_country"] == "NZ"
        assert "NEVER-SHOW-THIS-TOKEN" not in settings.text

        dl = client.get("/api/downloads/settings")
        assert dl.status_code == 200
        data = dl.json()
        assert data["tidal"]["status"] == "ready"
        assert data["tidal"]["signed_in"] is True
        assert data["tidal"]["account"] == "55"
        assert "tidal" in data["sources"] and "spotify" in data["sources"]
        assert "NEVER-SHOW-THIS-TOKEN" not in dl.text
