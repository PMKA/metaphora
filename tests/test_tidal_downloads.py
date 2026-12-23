"""Provider-aware Downloader: Tidal dispatch, fallback, pacing, pauses, duplicate guards."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from metaphora.acquire.download import Downloader
from metaphora.acquire.tidal import TidalFetcher, TidalResolver
from metaphora.config import Settings
from metaphora.db.engine import Database, DbKeyValueStore
from metaphora.db.tables import Download, Track, utcnow
from tests.tidal_helpers import (
    FakeApi,
    make_settings,
    make_tagged_flac,
    make_track,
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

SPOTIFY_BIN = """#!/bin/sh
out=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    *) shift ;;
  esac
done
mkdir -p "$out"
if [ -n "$SPOTIFY_MARKER" ]; then
  touch "$SPOTIFY_MARKER/spotify"
  n=$(ls "$SPOTIFY_MARKER" | wc -l | tr -d ' ')
  if [ -f "$SPOTIFY_MARKER/max" ]; then read m < "$SPOTIFY_MARKER/max"; else m=0; fi
  if [ "$n" -gt "$m" ]; then echo "$n" > "$SPOTIFY_MARKER/max"; fi
  sleep 1
  rm -f "$SPOTIFY_MARKER/spotify"
fi
echo fake > "$out/Fake Artist - Fake Song.flac"
"""


async def make_env(
    db: Database,
    tmp_path: Path,
    *,
    api: FakeApi,
    tiddl_body: str | None = None,
    library_has: object | None = None,
    tiddl_good: Path | None = None,
    **setting_overrides: object,
) -> tuple[Downloader, Settings, TidalFetcher]:
    tiddl_dir = tmp_path / "tiddl"
    write_auth(tiddl_dir)
    good = tiddl_good or make_tagged_flac(tmp_path / "good.flac", isrc="SPOTIFYISRC")
    body = tiddl_body or f"cp '{good}' \"$dir/Fake Artist - Fake Song.flac\"\n"
    script = write_script(tmp_path / "tiddl-bin", TIDDL_PRELUDE + body)
    spotify = tmp_path / "spotify-bin"
    spotify.write_text(SPOTIFY_BIN)
    spotify.chmod(0o755)
    settings = make_settings(
        tmp_path,
        tiddl_path=tiddl_dir,
        tiddl_bin=script,
        download_bin=spotify,
        **setting_overrides,
    )
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _r: httpx.Response(404)))
    fetcher = TidalFetcher(settings, http=http, resolver=TidalResolver(api))
    dl = Downloader(db, settings, tidal=fetcher, library_has=library_has)  # type: ignore[arg-type]
    return dl, settings, fetcher


async def add_track(db: Database, track: Track) -> None:
    async with db.session() as s:
        s.add(track)


async def row(db: Database, source_id: str, source: str) -> Download | None:
    async with db.session() as s:
        return await s.get(Download, (source_id, source))


def match_api(tid: str = "49841214") -> FakeApi:
    track = tidal_track(tid, duration_s=0, isrc="SPOTIFYISRC")
    return FakeApi(by_isrc={"SPOTIFYISRC": [track]}, default_search=[track])


async def test_tidal_dispatch_records_match_and_files(tmp_path: Path, db: Database) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    dl, settings, fetcher = await make_env(db, tmp_path, api=match_api())
    assert await dl.enqueue(["t1"]) == 1
    job = await row(db, "t1", "tidal")
    assert job is not None and job.source == "tidal" and job.quality == "high"
    await dl.start()
    done = await wait_for(db, "t1", "done", source="tidal")
    assert done.provider_id == "49841214"
    assert done.matched_by == "isrc" and done.match_score == 100.0
    assert done.matched_label and "Fake Artist - Fake Song" in done.matched_label
    assert done.file_name == "Fake Artist - Fake Song.flac"
    assert (settings.inbox_dir / done.file_name).exists()
    assert "ISRC SPOTIFYISRC" in done.error and "expected SPOTIFYISRC" in done.error
    assert await row(db, "t1", "spotify") is None
    await dl.stop()
    await fetcher.close()


async def test_tidal_no_match_falls_back_to_spotify(tmp_path: Path, db: Database) -> None:
    await add_track(db, make_track("t1", isrc=None, duration_ms=100))
    api = FakeApi(default_search=[tidal_track("999", title="Fake Song (Live)", duration_s=0)])
    dl, _settings, fetcher = await make_env(db, tmp_path, api=api)
    assert await dl.enqueue(["t1"]) == 1
    await dl.start()
    failed = await wait_for(db, "t1", "no_match", source="tidal")
    assert "different version" in failed.error
    spotify = await wait_for(db, "t1", "done", source="spotify")
    assert spotify.source == "spotify"
    await dl.stop()
    await fetcher.close()


async def test_tidal_atmos_only_candidates_are_refused_without_downloading(
    tmp_path: Path, db: Database
) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    marker = tmp_path / "tiddl-ran"
    atmos = tidal_track("237983578", duration_s=0, isrc="SPOTIFYISRC", audio_modes=("DOLBY_ATMOS",))
    api = FakeApi(by_isrc={"SPOTIFYISRC": [atmos]}, default_search=[atmos])
    dl, _settings, fetcher = await make_env(
        db,
        tmp_path,
        api=api,
        tiddl_body=f"touch '{marker}'\n",
        spotify_download_enabled=False,
    )
    assert await dl.enqueue(["t1"]) == 1
    await dl.start()
    refused = await wait_for(db, "t1", "no_match", source="tidal")
    assert "Dolby Atmos" in refused.error
    assert not marker.exists()
    assert await row(db, "t1", "spotify") is None
    await dl.stop()
    await fetcher.close()


async def test_tidal_no_match_without_spotify_does_not_fallback(
    tmp_path: Path, db: Database
) -> None:
    await add_track(db, make_track("t1", isrc=None, duration_ms=100))
    api = FakeApi(default_search=[tidal_track("999", title="Fake Song (Live)", duration_s=0)])
    dl, _settings, fetcher = await make_env(db, tmp_path, api=api, spotify_download_enabled=False)
    assert await dl.enqueue(["t1"]) == 1
    await dl.start()
    await wait_for(db, "t1", "no_match", source="tidal")
    await asyncio.sleep(0.2)
    assert await row(db, "t1", "spotify") is None
    await dl.stop()
    await fetcher.close()


async def test_both_providers_disabled_queues_nothing(tmp_path: Path, db: Database) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    dl, _settings, fetcher = await make_env(
        db, tmp_path, api=match_api(), tidal_enabled=False, spotify_download_enabled=False
    )
    assert await dl.enqueue(["t1"]) == 0
    await fetcher.close()


async def test_tidal_no_flac_falls_back_to_spotify(tmp_path: Path, db: Database) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    good = make_tagged_flac(tmp_path / "good.flac", isrc="TIDALISRC")
    dl, settings, fetcher = await make_env(
        db,
        tmp_path,
        api=match_api(),
        tiddl_body=f"cp '{good}' \"$dir/Fake Song.m4a\"\n",
        tiddl_good=good,
    )
    assert await dl.enqueue(["t1"]) == 1
    await dl.start()
    failed = await wait_for(db, "t1", "no_flac", source="tidal")
    assert "No FLAC on Tidal" in failed.error
    await wait_for(db, "t1", "done", source="spotify")
    assert list(settings.inbox_dir.rglob("*.m4a")) == []
    await dl.stop()
    await fetcher.close()


async def test_crashing_track_does_not_pause_tidal(tmp_path: Path, db: Database) -> None:
    """One track that always crashes tiddl fails alone; the rows behind it still run."""
    await add_track(db, make_track("t1", isrc="ISRCBAD", duration_ms=100))
    await add_track(db, make_track("t2", isrc="ISRCGOOD", duration_ms=100))
    source = make_tagged_flac(tmp_path / "src.flac", isrc="ISRCGOOD")
    crash = Path(__file__).parent / "fixtures" / "tiddl_crash_no_release_date.txt"
    attempts = tmp_path / "attempts"
    dl, _settings, fetcher = await make_env(
        db,
        tmp_path,
        api=FakeApi(
            by_isrc={
                "ISRCBAD": [tidal_track("666", duration_s=0, isrc="ISRCBAD")],
                "ISRCGOOD": [tidal_track("777", duration_s=0, isrc="ISRCGOOD")],
            }
        ),
        tiddl_body=(
            'case "$*" in\n'
            f"  *track/666*) echo x >> '{attempts}'; cat '{crash}'; exit 1 ;;\n"
            f"  *) cp '{source}' \"$dir/Fake Artist - Fake Song.flac\" ;;\n"
            "esac\n"
        ),
    )
    # Tidal only: no other source can take the failing row off the queue.
    await dl.set_source_order(["tidal"])
    await dl.set_source_mode("single")
    # Three rounds: retrying the bad row never parks the source either.
    for _ in range(3):
        assert await dl.enqueue(["t1"]) == 1
        await dl.start()
        failed = await wait_for(db, "t1", "failed", source="tidal")
        assert "Invalid isoformat string" in failed.error
        assert await dl.paused_until("tidal") is None
        await dl.stop()
    assert len(attempts.read_text().split()) == 3
    assert await DbKeyValueStore(db, prefix="dl:").get("tidal:pause_streak") is None

    assert await dl.enqueue(["t2"]) == 1
    await dl.start()
    await wait_for(db, "t2", "done", source="tidal")
    await dl.stop()
    await fetcher.close()


async def test_tidal_rate_limit_pauses_tidal_and_falls_back(tmp_path: Path, db: Database) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    dl, _settings, fetcher = await make_env(
        db,
        tmp_path,
        api=match_api(),
        tiddl_body="echo 'API Error: Too many requests, 429/0' >&2\nexit 1\n",
    )
    assert await dl.enqueue(["t1"]) == 1
    await dl.start()

    limited = await wait_for(db, "t1", "rate_limited", source="tidal")
    assert "paused" in limited.error.lower()
    assert await dl.paused_until("tidal") is not None
    assert await dl.paused_until("spotify") is None
    # One attempt per source: the rate-limited Tidal row falls to Spotify.
    fallback = await wait_for(db, "t1", "done", source="spotify")
    assert [(a["source"], a["status"]) for a in fallback.attempts] == [
        ("tidal", "rate_limited"),
        ("spotify", "ok"),
    ]
    await dl.stop()

    # Spotify jobs still run while Tidal is paused.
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
    await wait_for(db, "t2", "done", source="spotify")
    still = await row(db, "t1", "tidal")
    assert still is not None and still.status == "rate_limited"
    await dl.stop()
    await fetcher.close()


async def test_tidal_pause_doubles_and_resets_on_success(tmp_path: Path, db: Database) -> None:
    dl, _settings, fetcher = await make_env(db, tmp_path, api=FakeApi())
    store = DbKeyValueStore(db, prefix="dl:")
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    await store.set("tidal:paused_until", past)
    await store.set("tidal:pause_streak", "2")
    until = await dl._pause("tidal")
    remaining = (until - datetime.now(UTC)).total_seconds()
    assert 3500 <= remaining <= 3700  # 15 min * 2^2 = 1 h
    assert await store.get("tidal:pause_streak") == "3"

    async with db.session() as s:
        s.add(
            Download(
                source_id="x",
                source="tidal",
                url="u",
                title="Fake Song",
                artists=["Fake Artist"],
                quality="high",
                status="running",
            )
        )
        job = await s.get(Download, ("x", "tidal"))
        assert job is not None
    await dl._finish(job, "done")
    assert await store.get("tidal:pause_streak") is None
    await fetcher.close()


async def test_tidal_hourly_cap_stops_tidal_until_window_moves(
    tmp_path: Path, db: Database
) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    await add_track(db, make_track("t2", isrc="SPOTIFYISRC", duration_ms=100))
    async with db.session() as s:
        s.add(
            Download(
                source_id="t1",
                source="tidal",
                url="u1",
                title="Fake Song",
                artists=["Fake Artist"],
                quality="high",
                status="done",
                started_at=utcnow(),
            )
        )
    dl, _settings, fetcher = await make_env(db, tmp_path, api=match_api(), tidal_hourly_cap=1)
    assert await dl.tidal_cap_reached() is True
    assert await dl.enqueue(["t2"]) == 1
    await dl.start()
    await asyncio.sleep(0.6)
    waiting = await row(db, "t2", "tidal")
    assert waiting is not None and waiting.status == "queued"
    await dl.stop()

    async with db.session() as s:
        old = await s.get(Download, ("t1", "tidal"))
        assert old is not None
        old.started_at = utcnow() - timedelta(hours=2)
    assert await dl.tidal_cap_reached() is False
    await dl.start()
    await wait_for(db, "t2", "done", source="tidal")
    await dl.stop()
    await fetcher.close()


async def test_duplicate_guards_and_retry(tmp_path: Path, db: Database) -> None:
    # 1. Already matched in the library.
    await add_track(db, make_track("inlib", target_id="nd1", isrc="SPOTIFYISRC", duration_ms=100))
    # 2. Already has an active/done job from another provider.
    await add_track(db, make_track("active", isrc="SPOTIFYISRC", duration_ms=100))
    async with db.session() as s:
        s.add(
            Download(
                source_id="active",
                source="spotify",
                url="u",
                title="Fake Song",
                artists=["Fake Artist"],
                quality="flac",
                status="queued",
            )
        )
    # 3. Library check callback says it is already in Navidrome.
    await add_track(db, make_track("remote", isrc="SPOTIFYISRC", duration_ms=100))
    # 4. A refused row can be retried on request.
    await add_track(db, make_track("refused", isrc="SPOTIFYISRC", duration_ms=100))
    async with db.session() as s:
        s.add(
            Download(
                source_id="refused",
                source="tidal",
                url="u",
                title="Fake Song",
                artists=["Fake Artist"],
                quality="high",
                status="no_match",
                error="Tidal: different version",
            )
        )

    async def in_library(track: Track) -> bool:
        return track.source_id == "remote"

    dl, _settings, fetcher = await make_env(
        db,
        tmp_path,
        api=match_api(),
        library_has=in_library,
        spotify_download_enabled=False,
    )
    assert await dl.enqueue(["inlib"]) == 0
    assert await dl.enqueue(["active"]) == 0
    assert await dl.enqueue(["remote"]) == 0
    assert await dl.enqueue(["refused"]) == 0  # skipped as refused without retry
    assert await dl.enqueue(["refused"], retry=True) == 1
    retried = await row(db, "refused", "tidal")
    assert retried is not None and retried.status == "queued"
    assert retried.error == "" and retried.provider_id is None
    await dl.start()
    await wait_for(db, "refused", "done", source="tidal")
    await dl.stop()
    await fetcher.close()


async def test_same_tidal_track_is_not_downloaded_twice(tmp_path: Path, db: Database) -> None:
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    await add_track(db, make_track("t2", isrc="SPOTIFYISRC", duration_ms=100))
    dl, _settings, fetcher = await make_env(db, tmp_path, api=match_api(), download_workers=1)
    assert await dl.enqueue(["t1", "t2"]) == 2
    await dl.start()
    await wait_for(db, "t1", "done", source="tidal")
    second = await wait_for(db, "t2", "skipped", source="tidal")
    assert "Same Tidal track as t1" in second.error
    await dl.stop()
    await fetcher.close()


async def test_worker_pool_runs_tidal_and_spotify_together(
    tmp_path: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    markers = tmp_path / "markers"
    markers.mkdir()
    monkeypatch.setenv("SPOTIFY_MARKER", str(markers))
    good = make_tagged_flac(tmp_path / "good.flac", isrc="SPOTIFYISRC")
    tiddl_body = (
        f'touch "{markers}/tidal"\n'
        f"n=$(ls '{markers}' | wc -l | tr -d ' ')\n"
        f"m=$(cat '{markers}/max' 2>/dev/null || echo 0)\n"
        f'[ "$n" -gt "$m" ] && echo "$n" > \'{markers}/max\'\n'
        "sleep 1\n"
        f'rm -f "{markers}/tidal"\n'
        f"cp '{good}' \"$dir/Fake Artist - Fake Song.flac\"\n"
    )
    await add_track(db, make_track("t1", isrc="SPOTIFYISRC", duration_ms=100))
    await add_track(db, make_track("t2", isrc="SPOTIFYISRC", duration_ms=100))
    dl, _settings, fetcher = await make_env(
        db, tmp_path, api=match_api(), tiddl_body=tiddl_body, tiddl_good=good
    )
    await dl.set_workers(2)
    async with db.session() as s:
        s.add(
            Download(
                source_id="t1",
                source="tidal",
                url="u1",
                title="Fake Song",
                artists=["Fake Artist"],
                quality="high",
                status="queued",
            )
        )
        s.add(
            Download(
                source_id="t2",
                source="spotify",
                url="u2",
                title="Fake Song",
                artists=["Fake Artist"],
                quality="flac",
                status="queued",
            )
        )
    await dl.start()
    await wait_for(db, "t1", "done", source="tidal", timeout=20)
    await wait_for(db, "t2", "done", source="spotify", timeout=20)
    assert int((markers / "max").read_text().strip()) >= 2
    await dl.stop()
    await fetcher.close()
