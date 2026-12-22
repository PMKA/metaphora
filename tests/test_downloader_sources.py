"""Downloader source settings: order/mode, single-source refusal, fallbacks,
quality capabilities and in-app login state."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from metaphora.acquire.download import Downloader
from metaphora.acquire.sources import declared_qualities
from metaphora.acquire.tidal import TidalApi, TidalAuth, TidalFetcher
from metaphora.config import Settings
from metaphora.db.engine import Database
from metaphora.db.tables import Download
from tests.test_api import make_app, setup_and_login
from tests.test_tidal_downloads import add_track, make_env, match_api, row
from tests.tidal_helpers import (
    FakeApi,
    make_settings,
    make_tagged_flac,
    make_track,
    tidal_track,
    wait_for,
    wait_until,
    write_auth,
    write_script,
)


def spotify_script(path: Path, body: str) -> Path:
    return write_script(
        path,
        'out=""\n'
        'while [ $# -gt 0 ]; do case "$1" in -o) out="$2"; shift 2;; *) shift;; esac; done\n'
        'mkdir -p "$out"\n' + body,
    )


async def test_source_order_uses_env_default_and_db_override(tmp_path: Path, db: Database) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    dl, _settings, fetcher = await make_env(
        db, tmp_path, api=match_api(), download_sources="spotify,tidal"
    )
    assert await dl.source_order() == ["spotify", "tidal"]
    assert await dl.enqueue(["t1"]) == 1
    assert await row(db, "t1", "spotify") is not None
    assert await row(db, "t1", "tidal") is None

    await dl.set_source_order(["tidal", "spotify"])
    assert await dl.source_order() == ["tidal", "spotify"]
    await fetcher.close()


async def test_order_always_lists_every_known_source_and_enable_filters(
    tmp_path: Path, db: Database
) -> None:
    dl, _settings, fetcher = await make_env(db, tmp_path, api=FakeApi())
    await dl.set_source_order(["spotify"])
    assert await dl.source_order() == ["spotify", "tidal"]
    await dl.set_source_enabled("spotify", False)
    assert await dl.enabled_sources() == ["tidal"]
    assert await dl.eligible_sources() == ["tidal"]
    with pytest.raises(ValueError):
        await dl.set_source_order(["qobuz"])
    await fetcher.close()


async def test_single_source_mode_refuses_other_sources_plainly(
    tmp_path: Path, db: Database
) -> None:
    await add_track(db, make_track("t1", isrc=None, duration_ms=100))
    api = FakeApi(default_search=[tidal_track("999", title="Fake Song (Live)", duration_s=0)])
    dl, _settings, fetcher = await make_env(db, tmp_path, api=api)
    await dl.set_source_mode("single")
    assert await dl.eligible_sources() == ["tidal"]
    assert await dl.enqueue(["t1"]) == 1
    assert await row(db, "t1", "spotify") is None  # not queued at all

    await dl.start()
    refused = await wait_for(db, "t1", "no_match", source="tidal")
    assert "single-source mode" in refused.error
    assert "Spotify not tried" in refused.error
    await asyncio.sleep(0.3)
    assert await row(db, "t1", "spotify") is None
    await dl.stop()

    # A queued row for a source that single mode does not allow is refused, not run.
    await add_track(db, make_track("t2", isrc="SPOTIFYISRC", duration_ms=100))
    async with db.session() as s:
        s.add(
            Download(
                source_id="t2",
                source="spotify",
                url="https://open.spotify.com/track/t2",
                title="Fake Song",
                artists=["Fake Artist"],
                quality="flac",
                status="queued",
            )
        )
    await dl.start()
    blocked = await wait_for(db, "t2", "blocked", source="spotify")
    assert "single-source mode" in blocked.error
    assert "Tidal" in blocked.error
    await dl.stop()
    await fetcher.close()


async def test_single_source_uses_first_enabled_in_order(tmp_path: Path, db: Database) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    dl, _settings, fetcher = await make_env(db, tmp_path, api=match_api())
    await dl.set_source_order(["spotify", "tidal"])
    await dl.set_source_mode("single")
    assert await dl.single_source() == "spotify"
    assert await dl.enqueue(["t1"]) == 1
    assert await row(db, "t1", "spotify") is not None
    assert await row(db, "t1", "tidal") is None
    await fetcher.close()


async def test_attempts_chain_records_tidal_refusal_then_spotify_ok(
    tmp_path: Path, db: Database
) -> None:
    await add_track(db, make_track("t1", isrc=None, duration_ms=100))
    api = FakeApi(default_search=[tidal_track("999", title="Fake Song (Live)", duration_s=0)])
    dl, _settings, fetcher = await make_env(db, tmp_path, api=api)
    assert await dl.enqueue(["t1"]) == 1
    await dl.start()
    tidal_row = await wait_for(db, "t1", "no_match", source="tidal")
    assert "single-source mode" not in tidal_row.error
    done = await wait_for(db, "t1", "done", source="spotify")
    expected = [("tidal", "no_match"), ("spotify", "ok")]
    assert [(a["source"], a["status"]) for a in done.attempts] == expected
    tidal_row = await row(db, "t1", "tidal")
    assert tidal_row is not None
    assert [(a["source"], a["status"]) for a in tidal_row.attempts] == expected
    assert done.attempts[0]["reason"]
    await dl.stop()
    await fetcher.close()


async def test_tidal_not_found_falls_back_to_spotify(tmp_path: Path, db: Database) -> None:
    await add_track(db, make_track("t1", isrc=None, duration_ms=100))
    dl, _settings, fetcher = await make_env(db, tmp_path, api=FakeApi())
    assert await dl.enqueue(["t1"]) == 1
    await dl.start()
    not_found = await wait_for(db, "t1", "not_found", source="tidal")
    assert "No Tidal search results" in not_found.error
    await wait_for(db, "t1", "done", source="spotify")
    await dl.stop()
    await fetcher.close()


async def test_tidal_download_error_falls_back_to_spotify(tmp_path: Path, db: Database) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    dl, _settings, fetcher = await make_env(
        db,
        tmp_path,
        api=match_api(),
        tiddl_body="echo 'download exploded' >&2\nexit 2\n",
    )
    assert await dl.enqueue(["t1"]) == 1
    await dl.start()
    failed = await wait_for(db, "t1", "failed", source="tidal")
    assert "exploded" in failed.error
    await wait_for(db, "t1", "done", source="spotify")
    await dl.stop()
    await fetcher.close()


async def test_tidal_verification_failure_falls_back_to_spotify(
    tmp_path: Path, db: Database
) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    wrong = make_tagged_flac(tmp_path / "wrong.flac", isrc="WRONGISRC")
    dl, _settings, fetcher = await make_env(
        db,
        tmp_path,
        api=match_api(),
        tiddl_body=f"cp '{wrong}' \"$dir/Fake Artist - Fake Song.flac\"\n",
        tiddl_good=wrong,
    )
    assert await dl.enqueue(["t1"]) == 1
    await dl.start()
    refused = await wait_for(db, "t1", "no_match", source="tidal")
    assert "Verification failed" in refused.error
    await wait_for(db, "t1", "done", source="spotify")
    assert list((tmp_path / "inbox").rglob("*.flac")) != []
    await dl.stop()
    await fetcher.close()


async def test_spotify_rate_limit_pauses_spotify_and_falls_back_to_tidal(
    tmp_path: Path, db: Database
) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    script = spotify_script(
        tmp_path / "spotify-throttle",
        "echo 'Spotify is rate limiting this account; wait and run the command again'\nexit 1\n",
    )
    dl, settings, fetcher = await make_env(db, tmp_path, api=match_api())
    settings.download_bin = script
    await dl.set_source_order(["spotify", "tidal"])
    assert await dl.enqueue(["t1"]) == 1
    await dl.start()
    limited = await wait_for(db, "t1", "rate_limited", source="spotify")
    assert "paused" in limited.error.lower()
    assert await dl.paused_until("spotify") is not None
    await wait_for(db, "t1", "done", source="tidal")
    await dl.stop()
    await fetcher.close()


async def test_spotify_no_flac_and_download_error_fall_back_to_tidal(
    tmp_path: Path, db: Database
) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    no_flac = spotify_script(
        tmp_path / "spotify-noflac",
        "echo 'this track does not offer the requested format (flac)'\nexit 1\n",
    )
    dl, settings, fetcher = await make_env(db, tmp_path, api=match_api())
    settings.download_bin = no_flac
    await dl.set_source_order(["spotify", "tidal"])
    assert await dl.enqueue(["t1"]) == 1
    await dl.start()
    await wait_for(db, "t1", "no_flac", source="spotify")
    await wait_for(db, "t1", "done", source="tidal")
    await dl.stop()
    await fetcher.close()

    # Generic Spotify download error also falls back.
    await add_track(db, make_track("t2", isrc="SPOTIFYISRC2", duration_ms=100))
    broken = spotify_script(tmp_path / "spotify-broken", "echo 'boom'\nexit 3\n")
    api2 = FakeApi(
        by_isrc={"SPOTIFYISRC2": [tidal_track("49841215", duration_s=0, isrc="SPOTIFYISRC2")]}
    )
    good2 = make_tagged_flac(tmp_path / "good2.flac", isrc="SPOTIFYISRC2")
    dl2, settings2, fetcher2 = await make_env(db, tmp_path, api=api2, tiddl_good=good2)
    settings2.download_bin = broken
    await dl2.set_source_order(["spotify", "tidal"])
    assert await dl2.enqueue(["t2"]) == 1
    await dl2.start()
    failed = await wait_for(db, "t2", "failed", source="spotify")
    assert "boom" in failed.error
    await wait_for(db, "t2", "done", source="tidal")
    await dl2.stop()
    await fetcher2.close()


async def test_at_most_one_attempt_per_source_and_done_not_retried(
    tmp_path: Path, db: Database
) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    tidal_marker = tmp_path / "tidal-calls"
    spotify_marker = tmp_path / "spotify-calls"
    broken = spotify_script(
        tmp_path / "spotify-fail",
        f"echo x >> '{spotify_marker}'\nexit 1\n",
    )
    dl, settings, fetcher = await make_env(
        db,
        tmp_path,
        api=match_api(),
        tiddl_body=f"echo x >> '{tidal_marker}'\necho 'boom' >&2\nexit 2\n",
    )
    settings.download_bin = broken
    await dl.set_source_order(["tidal", "spotify"])
    assert await dl.enqueue(["t1"]) == 1
    await dl.start()
    await wait_for(db, "t1", "failed", source="tidal")
    await wait_for(db, "t1", "failed", source="spotify")
    await asyncio.sleep(0.6)
    assert len(tidal_marker.read_text().splitlines()) == 1
    assert len(spotify_marker.read_text().splitlines()) == 1
    spotify_row = await row(db, "t1", "spotify")
    assert spotify_row is not None
    assert [(a["source"], a["status"]) for a in spotify_row.attempts] == [
        ("tidal", "failed"),
        ("spotify", "failed"),
    ]
    # Nothing loops back into a source that was already tried.
    assert await row(db, "t1", "tidal") is not None
    assert (await row(db, "t1", "tidal")).status == "failed"  # type: ignore[union-attr]
    await dl.stop()
    await fetcher.close()


async def test_track_done_on_source_a_is_not_queued_on_b(tmp_path: Path, db: Database) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    dl, _settings, fetcher = await make_env(db, tmp_path, api=match_api())
    assert await dl.enqueue(["t1"]) == 1
    await dl.start()
    await wait_for(db, "t1", "done", source="tidal")
    assert await dl.enqueue_fallback("t1", "tidal") is False
    await asyncio.sleep(0.3)
    assert await row(db, "t1", "spotify") is None
    await dl.stop()
    await fetcher.close()


async def test_tidal_quality_capabilities_probe_and_fallback(tmp_path: Path, db: Database) -> None:
    api = FakeApi(
        subscription={
            "status": "ACTIVE",
            "subscription": {"type": "HIFI_PLUS"},
            "highestSoundQuality": "HI_RES_LOSSLESS",
            "premiumAccess": True,
        }
    )
    _dl, _settings, fetcher = await make_env(db, tmp_path, api=api)
    fetcher.api = api  # type: ignore[assignment]
    options = await fetcher.qualities()
    assert [o.id for o in options] == ["high", "max"]
    assert all("FLAC" in o.label for o in options)
    assert all(o.available is True for o in options)
    # Cached: a second call does not ask the API again.
    await fetcher.qualities()
    assert api.calls.count("subscription") == 1
    await fetcher.close()

    standard = FakeApi(
        subscription={
            "status": "ACTIVE",
            "highestSoundQuality": "LOSSLESS",
            "premiumAccess": True,
        }
    )
    _dl2, _settings2, fetcher2 = await make_env(db, tmp_path, api=standard)
    fetcher2.api = standard  # type: ignore[assignment]
    options2 = {o.id: o for o in await fetcher2.qualities()}
    assert options2["high"].available is True
    assert options2["max"].available is False
    await fetcher2.close()

    failing = FakeApi(subscription_error=RuntimeError("no subscription endpoint"))
    _dl3, _settings3, fetcher3 = await make_env(db, tmp_path, api=failing)
    fetcher3.api = failing  # type: ignore[assignment]
    options3 = await fetcher3.qualities()
    assert [o.id for o in options3] == ["high", "max"]
    assert all(o.available is None for o in options3)  # declared fallback, never empty
    await fetcher3.close()


async def test_spotify_qualities_declared_menu_never_empty() -> None:
    options = declared_qualities("spotify")
    assert options and options[0].id == "flac" and "FLAC" in options[0].label


async def test_retry_can_target_a_specific_source_row(tmp_path: Path, db: Database) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    async with db.session() as s:
        s.add(
            Download(
                source_id="t1",
                source="tidal",
                url="u",
                title="Fake Song",
                artists=["Fake Artist"],
                quality="high",
                status="failed",
                error="boom",
            )
        )
        s.add(
            Download(
                source_id="t1",
                source="spotify",
                url="u",
                title="Fake Song",
                artists=["Fake Artist"],
                quality="flac",
                status="failed",
                error="boom",
            )
        )
    dl, _settings, fetcher = await make_env(db, tmp_path, api=FakeApi())
    assert await dl.enqueue(["t1"], retry=True, retry_source="tidal") == 1
    tidal_row = await row(db, "t1", "tidal")
    spotify_row = await row(db, "t1", "spotify")
    assert tidal_row is not None and tidal_row.status == "queued"
    assert spotify_row is not None and spotify_row.status == "failed"
    await fetcher.close()


async def test_per_source_quality_is_saved_and_used(tmp_path: Path, db: Database) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    dl, _settings, fetcher = await make_env(db, tmp_path, api=match_api())
    await dl.set_source_quality("tidal", "max")
    assert await dl.source_quality("tidal") == "max"
    assert await dl.source_quality("spotify") == "flac"
    with pytest.raises(ValueError):
        await dl.set_source_quality("tidal", "ultra")
    assert await dl.enqueue(["t1"]) == 1
    tidal_row = await row(db, "t1", "tidal")
    assert tidal_row is not None and tidal_row.quality == "max"
    await fetcher.close()


async def test_expired_tidal_session_refreshes_before_reporting_expired(
    tmp_path: Path, db: Database
) -> None:
    tiddl = tmp_path / "tiddl"
    marker = tmp_path / "refresh-calls"
    write_auth(tiddl, token="OLD", expires_at=1)
    script = write_script(
        tmp_path / "tiddl-refresh",
        f'case " $* " in *" auth refresh "*) echo x >> "{marker}"; sleep 0.2; '
        'printf \'{"token":"NEW","refresh_token":"R2","expires_at":%s,'
        '"user_id":"42","country_code":"NZ"}\' "$(( $(date +%s) + 3600 ))" '
        '> "$TIDDL_PATH/auth.json";; esac\n',
    )
    settings = make_settings(tmp_path, tiddl_path=tiddl, tiddl_bin=script)
    fetcher = TidalFetcher(settings)
    first, second = await asyncio.gather(fetcher.status(), fetcher.status())
    assert first.status == "ready" and second.status == "ready"
    assert len(marker.read_text().splitlines()) == 1  # single-flight refresh once
    again = await fetcher.status()
    assert again.status == "ready"
    assert len(marker.read_text().splitlines()) == 1
    await fetcher.close()


async def test_expired_tidal_session_reports_expired_when_refresh_fails(
    tmp_path: Path,
) -> None:
    tiddl = tmp_path / "tiddl"
    marker = tmp_path / "refresh-calls"
    write_auth(tiddl, token="OLD", expires_at=1)
    script = write_script(
        tmp_path / "tiddl-refresh-fail",
        f'echo x >> "{marker}"\nexit 1\n',
    )
    settings = make_settings(tmp_path, tiddl_path=tiddl, tiddl_bin=script)
    fetcher = TidalFetcher(settings)
    status = await fetcher.status()
    assert status.status == "expired" and status.expired
    assert "Session expired" in status.detail
    assert len(marker.read_text().splitlines()) == 1
    await fetcher.close()


async def test_tidal_device_login_shows_link_and_code_then_done(tmp_path: Path) -> None:
    tiddl = tmp_path / "tiddl"
    tiddl.mkdir()
    marker = tmp_path / "login-starts"
    script = write_script(
        tmp_path / "tiddl-login",
        f'echo x >> "{marker}"\n'
        "echo \"Go to 'https://link.tidal.com/ABCDE' and complete authentication!\"\n"
        "sleep 0.3\n"
        'printf \'{"token":"SECRET-TOKEN-Z9","refresh_token":"R9","expires_at":%s,'
        '"user_id":"77","country_code":"NZ"}\' "$(( $(date +%s) + 3600 ))" '
        '> "$TIDDL_PATH/auth.json"\n',
    )
    settings = make_settings(tmp_path, tiddl_path=tiddl, tiddl_bin=script)
    fetcher = TidalFetcher(settings)
    started = await fetcher.start_login()
    assert started.state == "pending"
    assert started.url == "https://link.tidal.com/ABCDE"
    assert started.code == "ABCDE"
    assert "SECRET-TOKEN-Z9" not in str(started)
    # Single-flight: starting again returns the same pending login.
    again = await fetcher.start_login()
    assert again.state == "pending"
    await wait_until(lambda: fetcher.login_state().state == "done", timeout=5)
    assert len(marker.read_text().splitlines()) == 1
    done = fetcher.login_state()
    assert done.state == "done" and "SECRET-TOKEN-Z9" not in str(done)
    status = await fetcher.status()
    assert status.status == "ready" and status.account == "77"
    await fetcher.close()


async def test_tidal_device_login_failure_is_reported(tmp_path: Path) -> None:
    tiddl = tmp_path / "tiddl"
    script = write_script(tmp_path / "tiddl-login-fail", "exit 3\n")
    settings = make_settings(tmp_path, tiddl_path=tiddl, tiddl_bin=script)
    fetcher = TidalFetcher(settings)
    await fetcher.start_login()
    await wait_until(lambda: fetcher.login_state().state == "failed", timeout=5)
    state = fetcher.login_state()
    assert state.state == "failed" and "exit 3" in state.detail
    await fetcher.close()


async def test_tidal_refresh_api_uses_subscription_endpoint(tmp_path: Path) -> None:
    tiddl = tmp_path / "tiddl"
    write_auth(tiddl, token="TOK", user_id="55", country="NZ")
    import httpx

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"status": "ACTIVE", "highestSoundQuality": "HI_RES"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    auth = TidalAuth(tiddl)
    api = TidalApi(auth, http)
    data = await api.subscription()
    assert data["highestSoundQuality"] == "HI_RES"
    assert seen and "/users/55/subscription" in seen[0]
    await http.aclose()


def _login_app(tmp_path: Path, tiddl: Path, script: Path) -> object:
    return make_app(
        tmp_path,
        tiddl_path=tiddl,
        tiddl_bin=script,
        inbox_dir=tmp_path / "inbox",
        library_dir=tmp_path / "library",
        download_sources="tidal,spotify",
    )


def test_api_sources_settings_login_and_capabilities(tmp_path: Path) -> None:
    tiddl = tmp_path / "tiddl"
    write_auth(tiddl, token="API-SECRET-TOKEN", user_id="55", country="NZ")
    script = write_script(
        tmp_path / "tiddl-bin",
        'if [ "$1" = auth ] && [ "$2" = login ]; then\n'
        "  echo \"Go to 'https://link.tidal.com/WXYZ9' and complete authentication!\"\n"
        "  sleep 0.2\n"
        '  printf \'{"token":"API-SECRET-TOKEN","refresh_token":"R",'
        '"expires_at":%s,"user_id":"55","country_code":"NZ"}\' '
        '"$(( $(date +%s) + 3600 ))" > "$TIDDL_PATH/auth.json"\n'
        "fi\nexit 0\n",
    )
    with _login_app(tmp_path, tiddl, script) as client:  # type: ignore[attr-defined]
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        caps = client.get("/api/downloads/sources")
        assert caps.status_code == 200, caps.text
        body = caps.json()
        assert body["mode"] == "fallback"
        assert body["single_source"] == "tidal"
        names = [s["name"] for s in body["sources"]]
        assert names == ["tidal", "spotify"]
        for entry in body["sources"]:
            assert entry["qualities"], f"{entry['name']} has no formats"
            assert entry["label"] in ("Tidal", "Spotify")
        assert "API-SECRET-TOKEN" not in caps.text

        updated = client.put(
            "/api/downloads/settings",
            json={
                "mode": "single",
                "sources": ["spotify", "tidal"],
                "source_enabled": {"spotify": True, "tidal": True},
                "source_quality": {"tidal": "max"},
            },
            headers=headers,
        )
        assert updated.status_code == 200, updated.text
        settings = updated.json()
        assert settings["mode"] == "single"
        assert settings["sources"] == ["spotify", "tidal"]
        assert settings["tidal_quality"] == "max"
        by_name = {s["name"]: s for s in settings["source_list"]}
        assert by_name["spotify"]["allowed"] is True
        assert by_name["tidal"]["allowed"] is False
        assert by_name["tidal"]["quality"] == "max"
        assert settings["tidal"]["last_refreshed_at"] is not None
        assert settings["tidal"]["expires_at"] is not None
        assert settings["tidal"]["refresh_available"] is True

        bad = client.put(
            "/api/downloads/settings",
            json={"source_quality": {"tidal": "ultra"}},
            headers=headers,
        )
        assert bad.status_code == 400

        single = client.get("/api/downloads/sources").json()
        assert single["single_source"] == "spotify"

        login = client.post("/api/downloads/sources/tidal/login", headers=headers)
        assert login.status_code == 200, login.text
        started = login.json()
        assert started["url"] == "https://link.tidal.com/WXYZ9"
        assert started["code"] == "WXYZ9"
        assert "API-SECRET-TOKEN" not in login.text
        for _ in range(50):
            poll = client.get("/api/downloads/sources/tidal/login")
            assert poll.status_code == 200
            assert "API-SECRET-TOKEN" not in poll.text
            if poll.json()["state"] == "done":
                break
            time.sleep(0.1)
        else:
            raise AssertionError("Tidal login never completed")

        after = client.get("/api/downloads/settings")
        assert after.json()["tidal"]["status"] == "ready"
        assert "API-SECRET-TOKEN" not in after.text


def test_api_spotify_login_route_returns_redirect_and_state(tmp_path: Path) -> None:
    tiddl = tmp_path / "tiddl"
    script = write_script(tmp_path / "tiddl-bin", "exit 0\n")
    with make_app(
        tmp_path,
        tiddl_path=tiddl,
        tiddl_bin=script,
        spotify_client_id="client123",
        inbox_dir=tmp_path / "inbox",
        library_dir=tmp_path / "library",
    ) as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        started = client.post(
            "/api/downloads/sources/spotify/login", headers={"X-CSRF-Token": csrf}
        )
        assert started.status_code == 200, started.text
        body = started.json()
        assert body["state"] == "redirect"
        assert body["url"] and body["url"].startswith("https://accounts.spotify.com/authorize")
        state = client.get("/api/downloads/sources/spotify/login").json()
        assert state["state"] == "idle"


def test_migration_0008_adds_download_attempts_column(tmp_path: Path) -> None:
    import sqlite3

    from alembic import command
    from alembic.config import Config

    db_dir = Path(__file__).resolve().parents[1] / "src" / "metaphora" / "db"
    cfg = Config(str(db_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(db_dir / "migrations"))
    db_path = tmp_path / "old.db"
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    command.upgrade(cfg, "0007")
    con = sqlite3.connect(db_path)
    try:
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(downloads)")}
        assert "attempts" not in cols
    finally:
        con.close()
    command.upgrade(cfg, "head")
    con = sqlite3.connect(db_path)
    try:
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(downloads)")}
        assert "attempts" in cols
    finally:
        con.close()
    command.downgrade(cfg, "0007")
    con = sqlite3.connect(db_path)
    try:
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(downloads)")}
        assert "attempts" not in cols
    finally:
        con.close()


def test_db_key_backed_mode_and_defaults(tmp_path: Path) -> None:
    """Env stays the default; DB values override it."""
    import asyncio as _asyncio

    from metaphora.db.engine import migrate

    db_path = tmp_path / "m.db"
    migrate(db_path)
    db = Database(db_path)
    settings = Settings(
        data_dir=tmp_path,
        inbox_dir=tmp_path / "inbox",
        library_dir=tmp_path / "library",
        download_sources="spotify,tidal",
        download_source_mode="single",
    )
    dl = Downloader(db, settings)

    async def check() -> None:
        assert await dl.source_mode() == "single"
        assert await dl.source_order() == ["spotify", "tidal"]
        await dl.set_source_mode("fallback")
        assert await dl.source_mode() == "fallback"
        await db.close()

    _asyncio.run(check())
