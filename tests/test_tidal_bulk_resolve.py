"""scripts/tidal_bulk_resolve.py: database selection, outputs, resume and pacing."""

from __future__ import annotations

import asyncio
import csv
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from metaphora.acquire.tidal import (
    ResolveOutcome,
    TidalAuth,
    TidalError,
    TidalMatch,
    TidalRateLimited,
    TidalTrack,
    TidalUnauthorized,
)
from metaphora.db.engine import migrate
from tests.tidal_helpers import write_auth

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "tidal_bulk_resolve.py"
API_V1 = "https://api.tidal.com/v1"
API_V2 = "https://openapi.tidal.com/v2"
CSV_FIELDS = [
    "spotify_id",
    "spotify_artist",
    "spotify_title",
    "spotify_album",
    "spotify_duration_s",
    "spotify_isrc",
    "tidal_id",
    "tidal_title",
    "tidal_artist",
    "tidal_duration_s",
    "tidal_isrc",
    "method",
    "score",
    "decision",
    "reason",
    "rejected_1",
    "rejected_2",
]

_MODULE: ModuleType | None = None


def load_script() -> ModuleType:
    global _MODULE
    if _MODULE is None:
        spec = importlib.util.spec_from_file_location("tidal_bulk_resolve", SCRIPT)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        _MODULE = module
    return _MODULE


def insert_playlist(con: sqlite3.Connection, playlist_id: str, *, enabled: bool = True) -> None:
    con.execute(
        "INSERT INTO playlists (source_id, name, description, owner, owned_by_user, enabled, "
        "present, total, matched, skipped, status) "
        "VALUES (?, ?, '', '', 1, ?, 1, 0, 0, 0, 'ok')",
        (playlist_id, playlist_id, int(enabled)),
    )


def insert_track(
    con: sqlite3.Connection,
    source_id: str,
    *,
    title: str = "Fake Song",
    artists: tuple[str, ...] = ("Fake Artist",),
    album: str = "Album",
    duration_ms: int | None = 200_000,
    isrc: str | None = None,
    url: str | None = "default",
    target_id: str | None = None,
) -> None:
    resolved_url = f"https://open.spotify.com/track/{source_id}" if url == "default" else url
    con.execute(
        "INSERT INTO tracks (source_id, title, artists, album, duration_ms, isrc, url, "
        "target_id, method, score, reason, candidates, first_seen, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'none', 0.0, '', '[]', '2026-01-01', '2026-01-01')",
        (
            source_id,
            title,
            json.dumps(list(artists)),
            album,
            duration_ms,
            isrc,
            resolved_url,
            target_id,
        ),
    )


def add_to_playlist(
    con: sqlite3.Connection, playlist_id: str, track_id: str, position: int
) -> None:
    con.execute(
        "INSERT INTO playlist_tracks (playlist_id, position, track_id) VALUES (?, ?, ?)",
        (playlist_id, position, track_id),
    )


def insert_override(
    con: sqlite3.Connection, source_id: str, *, ignored: bool = False, target_id: str | None = None
) -> None:
    con.execute(
        "INSERT INTO overrides (source_id, target_id, ignored, created_at) "
        "VALUES (?, ?, ?, '2026-01-01')",
        (source_id, target_id, int(ignored)),
    )


def tidal_item(
    track_id: int,
    *,
    title: str = "Fake Song",
    artist: str = "Fake Artist",
    album: str = "Album",
    duration: int = 200,
    isrc: str | None = None,
    audio_modes: list[str] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": track_id,
        "title": title,
        "artists": [{"name": artist}],
        "album": {"title": album, "artist": {"name": artist}},
        "duration": duration,
    }
    if isrc is not None:
        item["isrc"] = isrc
    if audio_modes is not None:
        item["audioModes"] = audio_modes
    return item


def write_fixture(path: Path, tracks: list[dict[str, Any]]) -> Path:
    path.write_text(json.dumps({"tracks": tracks}), encoding="utf-8")
    return path


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == CSV_FIELDS
        return list(reader)


def run_script(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )


def test_bulk_dry_resolve_writes_review_csv_and_summary(tmp_path: Path) -> None:
    db_path = tmp_path / "metaphora.db"
    migrate(db_path)
    con = sqlite3.connect(db_path)
    try:
        insert_playlist(con, "p1")
        insert_playlist(con, "p2", enabled=False)

        insert_track(con, "s1", title="Fake Song", duration_ms=200_000, isrc="SPOTIFYISRC")
        add_to_playlist(con, "p1", "s1", 0)
        insert_track(
            con,
            "s2",
            title="Exact Song",
            duration_ms=181_500,
            isrc="SPOT2",
        )
        add_to_playlist(con, "p1", "s2", 1)
        insert_track(con, "s3", title="Long Song", duration_ms=246_500)
        add_to_playlist(con, "p1", "s3", 2)
        insert_track(con, "s4", title="Atmos Only", artists=("Atmosia",), duration_ms=200_000)
        add_to_playlist(con, "p1", "s4", 3)
        insert_track(con, "s5", title="Fuzzy Tune", artists=("Fuzzia",), duration_ms=200_000)
        add_to_playlist(con, "p1", "s5", 4)
        insert_track(con, "s6", title="Ignored Song")
        add_to_playlist(con, "p1", "s6", 5)
        insert_override(con, "s6", ignored=True)
        insert_track(con, "s7", title="Already Matched", target_id="nd-1")
        add_to_playlist(con, "p1", "s7", 6)
        insert_track(con, "s8", title="Disabled Playlist Song")
        add_to_playlist(con, "p2", "s8", 0)
        insert_track(con, "s9", title="No Url Song", url=None)
        add_to_playlist(con, "p1", "s9", 7)
        insert_track(
            con,
            "s10",
            title="Real Song",
            duration_ms=200_000,
            isrc="COLLIDE",
        )
        add_to_playlist(con, "p1", "s10", 8)
        insert_track(
            con,
            "s12",
            title="Nothing Here",
            artists=("Nobody",),
            duration_ms=200_000,
        )
        add_to_playlist(con, "p1", "s12", 9)
        con.commit()
    finally:
        con.close()

    fixture = write_fixture(
        tmp_path / "fixture.json",
        [
            tidal_item(100, title="Fake Song", duration=200, isrc="SPOTIFYISRC"),
            tidal_item(101, title="Exact Song", duration=180, isrc="TIDAL2"),
            tidal_item(102, title="Long Song", duration=176, isrc="TIDAL3"),
            tidal_item(
                103,
                title="Atmos Only",
                artist="Atmosia",
                duration=200,
                isrc="TIDAL4",
                audio_modes=["DOLBY_ATMOS"],
            ),
            tidal_item(
                104,
                title="Fuzzy Tunes",
                artist="Fuzzia",
                duration=200,
                isrc="TIDAL5",
            ),
            tidal_item(
                900,
                title="Unrelated Track",
                artist="Fake Artist",
                album="Other Album",
                duration=200,
                isrc="COLLIDE",
            ),
            tidal_item(901, title="Real Song", duration=200, isrc="REALISRC"),
        ],
    )
    out_dir = tmp_path / "out"
    result = run_script(
        "--db",
        str(db_path),
        "--out",
        str(out_dir),
        "--fixture",
        str(fixture),
        "--progress-every",
        "2",
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "Unmatched tracks in database: 7" in result.stdout
    assert "this run: 4 match / 3 refuse" in result.stdout
    assert "progress:" in result.stdout

    rows_list = read_csv_rows(out_dir / "tidal-dry-resolve.csv")
    assert [r["spotify_id"] for r in rows_list] == [
        "s4",
        "s2",
        "s1",
        "s5",
        "s3",
        "s12",
        "s10",
    ]
    rows = {r["spotify_id"]: r for r in rows_list}

    # ISRC match carries the full Spotify + Tidal data.
    s1 = rows["s1"]
    assert s1["spotify_artist"] == "Fake Artist"
    assert s1["spotify_title"] == "Fake Song"
    assert s1["spotify_album"] == "Album"
    assert s1["spotify_duration_s"] == "200"
    assert s1["spotify_isrc"] == "SPOTIFYISRC"
    assert s1["tidal_id"] == "100"
    assert s1["tidal_title"] == "Fake Song"
    assert s1["tidal_artist"] == "Fake Artist"
    assert s1["tidal_duration_s"] == "200"
    assert s1["tidal_isrc"] == "SPOTIFYISRC"
    assert s1["method"] == "isrc"
    assert s1["score"] == "100.0"
    assert s1["decision"] == "match"
    assert s1["reason"] == ""
    assert s1["rejected_1"] == ""

    # Exact match uses the real Spotify duration (181.5 s within the 3 s tolerance).
    s2 = rows["s2"]
    assert s2["spotify_duration_s"] == "181.5"
    assert s2["tidal_id"] == "101"
    assert s2["method"] == "exact"
    assert s2["decision"] == "match"
    assert s2["tidal_isrc"] == "TIDAL2"

    # Fuzzy match.
    s5 = rows["s5"]
    assert s5["tidal_id"] == "104"
    assert s5["method"] == "fuzzy"
    assert s5["decision"] == "match"
    assert float(s5["score"]) >= 90.0

    # The live-duration rule refuses the 246.5 s vs 176 s candidate.
    s3 = rows["s3"]
    assert s3["decision"] == "refuse"
    assert s3["reason"] == "different length"
    assert s3["tidal_id"] == "" and s3["method"] == "" and s3["score"] == ""
    assert s3["rejected_1"].startswith('102 "Long Song" by Fake Artist (176s, ISRC TIDAL3)')
    assert "different length" in s3["rejected_1"]

    # Atmos-only candidates are refused with their reason.
    s4 = rows["s4"]
    assert s4["decision"] == "refuse"
    assert s4["reason"] == "only Dolby Atmos-only Tidal candidates"
    assert s4["rejected_1"].startswith('103 "Atmos Only" by Atmosia (200s, ISRC TIDAL4)')
    assert "atmos_only" in s4["rejected_1"]

    # No Tidal search result is a refusal, not a crash.
    s12 = rows["s12"]
    assert s12["decision"] == "refuse"
    assert s12["reason"] == "No Tidal search results"

    # A colliding ISRC is rejected and the real track is found by title/artist.
    s10 = rows["s10"]
    assert s10["decision"] == "match"
    assert s10["method"] == "exact"
    assert s10["tidal_id"] == "901"
    assert s10["rejected_1"].startswith('900 "Unrelated Track" by Fake Artist')
    assert "isrc_conflict" in s10["rejected_1"]
    assert "different title" in s10["rejected_1"]

    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "Unmatched Spotify tracks in database: 7" in summary
    assert "Resolved: 7" in summary and "Pending: 0" in summary
    assert "| match | 4 |" in summary
    assert "| refuse | 3 |" in summary
    assert "| isrc | 1 |" in summary
    assert "| exact | 2 |" in summary
    assert "| fuzzy | 1 |" in summary
    assert "Fuzzy matches: 1" in summary
    assert "| different length | 1 |" in summary
    assert "| atmos_only | 1 |" in summary
    assert "| no_match | 1 |" in summary
    assert "| isrc_conflict | 1 |" in summary
    assert "| matches | 4 |" in summary
    assert "| duration differs by > 1 s | 1 |" in summary
    assert "| duration differs by > 3 s | 0 |" in summary
    assert "| ISRC matches | 1 |" in summary
    assert "| ISRC differs from Spotify | 2 |" in summary
    assert "| ISRC missing on Tidal (Spotify has one) | 0 |" in summary
    assert "| ISRC mismatch (differs or missing on Tidal) | 2 |" in summary
    assert "| Spotify has no ISRC (not comparable) | 1 |" in summary
    assert "Tracks that would be queued if only `match` rows are taken: 4" in summary
    assert "Download hours at 100 tracks/h cap: 0.04 h" in summary
    assert "Download size at 24 MB/track: 0.10 GB" in summary

    # Dry resolve never queues, downloads or writes to the database.
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("SELECT count(*) FROM downloads").fetchone()[0] == 0
        assert (
            con.execute("SELECT target_id FROM tracks WHERE source_id = 's4'").fetchone()[0] is None
        )
    finally:
        con.close()
    assert not (tmp_path / "tiddl").exists()


def test_bulk_dry_resolve_resumes_from_journal(tmp_path: Path) -> None:
    db_path = tmp_path / "metaphora.db"
    migrate(db_path)
    con = sqlite3.connect(db_path)
    try:
        insert_playlist(con, "p1")
        insert_track(
            con,
            "r1",
            title="Alpha Song",
            artists=("Alpha Artist",),
            duration_ms=200_000,
            isrc="ISRC1",
        )
        insert_track(
            con,
            "r2",
            title="Beta Song",
            artists=("Beta Artist",),
            duration_ms=200_000,
        )
        add_to_playlist(con, "p1", "r1", 0)
        add_to_playlist(con, "p1", "r2", 1)
        con.commit()
    finally:
        con.close()

    fixture = write_fixture(
        tmp_path / "fixture1.json",
        [tidal_item(501, title="Alpha Song", artist="Alpha Artist", duration=200, isrc="ISRC1")],
    )
    out_dir = tmp_path / "out"
    first = run_script(
        "--db",
        str(db_path),
        "--out",
        str(out_dir),
        "--fixture",
        str(fixture),
        "--limit",
        "1",
    )
    assert first.returncode == 0, first.stderr + first.stdout
    assert "to resolve: 2" in first.stdout
    assert "Resolving at most 1 this run" in first.stdout

    state_path = out_dir / "tidal-dry-resolve.state.jsonl"
    assert len(state_path.read_text(encoding="utf-8").splitlines()) == 1
    rows = {r["spotify_id"]: r for r in read_csv_rows(out_dir / "tidal-dry-resolve.csv")}
    assert rows["r1"]["decision"] == "match" and rows["r1"]["tidal_id"] == "501"
    assert rows["r2"]["decision"] == "" and rows["r2"]["tidal_id"] == ""
    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "Resolved: 1" in summary and "Pending: 1" in summary
    assert "| pending | 1 |" in summary
    assert "| match | 1 |" in summary

    # Second run: a different fixture would no longer match r1, but the journal
    # keeps r1's result and only resolves the remaining track.
    fixture2 = write_fixture(tmp_path / "fixture2.json", [])
    second = run_script(
        "--db",
        str(db_path),
        "--out",
        str(out_dir),
        "--fixture",
        str(fixture2),
    )
    assert second.returncode == 0, second.stderr + second.stdout
    assert "already resolved: 1" in second.stdout
    assert "to resolve: 1" in second.stdout
    assert len(state_path.read_text(encoding="utf-8").splitlines()) == 2
    rows = {r["spotify_id"]: r for r in read_csv_rows(out_dir / "tidal-dry-resolve.csv")}
    assert rows["r1"]["decision"] == "match" and rows["r1"]["tidal_id"] == "501"
    assert rows["r2"]["decision"] == "refuse"
    assert rows["r2"]["reason"] == "No Tidal search results"
    summary = (out_dir / "summary.md").read_text(encoding="utf-8")
    assert "Resolved: 2" in summary and "Pending: 0" in summary
    assert "| match | 1 |" in summary
    assert "| refuse | 1 |" in summary


def test_bulk_dry_resolve_uses_configured_fuzzy_min_score(tmp_path: Path) -> None:
    db_path = tmp_path / "metaphora.db"
    migrate(db_path)
    con = sqlite3.connect(db_path)
    try:
        insert_playlist(con, "p1")
        insert_track(
            con,
            "f1",
            title="Fuzzy Tune",
            artists=("Fuzzia",),
            duration_ms=200_000,
        )
        add_to_playlist(con, "p1", "f1", 0)
        con.commit()
    finally:
        con.close()
    fixture = write_fixture(
        tmp_path / "fixture.json",
        [tidal_item(104, title="Fuzzy Tunes", artist="Fuzzia", duration=200, isrc="TIDAL5")],
    )

    out_default = tmp_path / "out-default"
    default = run_script("--db", str(db_path), "--out", str(out_default), "--fixture", str(fixture))
    assert default.returncode == 0, default.stderr + default.stdout
    rows = read_csv_rows(out_default / "tidal-dry-resolve.csv")
    assert rows[0]["decision"] == "match" and rows[0]["method"] == "fuzzy"

    # The app's METAPHORA_FUZZY_MIN_SCORE setting moves the threshold here too.
    out_strict = tmp_path / "out-strict"
    strict = run_script(
        "--db",
        str(db_path),
        "--out",
        str(out_strict),
        "--fixture",
        str(fixture),
        env={**os.environ, "METAPHORA_FUZZY_MIN_SCORE": "99"},
    )
    assert strict.returncode == 0, strict.stderr + strict.stdout
    rows = read_csv_rows(out_strict / "tidal-dry-resolve.csv")
    assert rows[0]["decision"] == "refuse"
    assert rows[0]["tidal_id"] == ""
    assert rows[0]["reason"]


def _run_args(db: Path, out: Path) -> SimpleNamespace:
    return SimpleNamespace(
        db=db,
        out=out,
        fresh=False,
        limit=0,
        progress_every=100,
        hourly_cap=100,
        track_mb=24.0,
    )


def _good_outcome(track_id: str) -> ResolveOutcome:
    tidal = TidalTrack(
        id=f"tidal-{track_id}",
        title="Good Song",
        artists=("Good Artist",),
        duration_s=200,
        isrc="TIDALISRC",
    )
    return ResolveOutcome("matched", TidalMatch(tidal.id, "exact", 100.0, tidal))


def test_bulk_dry_resolve_continues_past_one_failing_track(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = load_script()
    db_path = tmp_path / "metaphora.db"
    migrate(db_path)
    con = sqlite3.connect(db_path)
    try:
        insert_playlist(con, "p1")
        insert_track(con, "bad", title="Bad Song", artists=("Bad Artist",))
        insert_track(con, "good", title="Good Song", artists=("Good Artist",))
        add_to_playlist(con, "p1", "bad", 0)
        add_to_playlist(con, "p1", "good", 1)
        con.commit()
    finally:
        con.close()

    calls: list[str] = []

    class FakeResolver:
        async def resolve(self, track: Any) -> ResolveOutcome:
            calls.append(track.source_id)
            if track.source_id == "bad":
                raise TidalError("Tidal unreachable: ConnectError")
            return _good_outcome(track.source_id)

    original = mod.build_resolver
    mod.build_resolver = lambda _args: (FakeResolver(), None)  # type: ignore[assignment]
    try:
        code = asyncio.run(mod.run(_run_args(db_path, tmp_path / "out")))
    finally:
        mod.build_resolver = original
    assert code == 1
    assert calls == ["bad", "good"]
    journal = (tmp_path / "out" / "tidal-dry-resolve.state.jsonl").read_text(encoding="utf-8")
    assert len(journal.splitlines()) == 1 and "good" in journal
    rows = {r["spotify_id"]: r for r in read_csv_rows(tmp_path / "out" / "tidal-dry-resolve.csv")}
    assert rows["bad"]["decision"] == ""
    assert rows["good"]["decision"] == "match"
    summary = (tmp_path / "out" / "summary.md").read_text(encoding="utf-8")
    assert "Resolved: 1" in summary and "Pending: 1" in summary
    assert "Tidal unreachable" in capsys.readouterr().err


def test_bulk_dry_resolve_stops_after_three_consecutive_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mod = load_script()
    db_path = tmp_path / "metaphora.db"
    migrate(db_path)
    con = sqlite3.connect(db_path)
    try:
        insert_playlist(con, "p1")
        for i, source_id in enumerate(["b1", "b2", "b3", "g4"]):
            insert_track(con, source_id, title=f"Song {i}", artists=("Artist",))
            add_to_playlist(con, "p1", source_id, i)
        con.commit()
    finally:
        con.close()

    calls: list[str] = []

    class FakeResolver:
        async def resolve(self, track: Any) -> ResolveOutcome:
            calls.append(track.source_id)
            if track.source_id.startswith("b"):
                raise TidalError("Tidal API error 503", status=503)
            return _good_outcome(track.source_id)

    original = mod.build_resolver
    mod.build_resolver = lambda _args: (FakeResolver(), None)  # type: ignore[assignment]
    try:
        code = asyncio.run(mod.run(_run_args(db_path, tmp_path / "out")))
    finally:
        mod.build_resolver = original
    assert code == 1
    assert calls == ["b1", "b2", "b3"]
    assert not (tmp_path / "out" / "tidal-dry-resolve.state.jsonl").exists()
    assert "3 consecutive Tidal errors" in capsys.readouterr().err


def test_bulk_reason_buckets_group_isrc_length_conflicts() -> None:
    mod = load_script()
    assert (
        mod.reason_bucket("only ISRC-length-conflicting Tidal candidates") == "isrc_length_conflict"
    )
    assert (
        mod.reason_bucket("only ISRC-conflicting or length-conflicting Tidal candidates")
        == "isrc_conflict_or_length"
    )


def test_request_pacer_stays_under_100_requests_per_minute() -> None:
    mod = load_script()
    now = [0.0]
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    pacer = mod.RequestPacer(100.0, clock=lambda: now[0], sleep=fake_sleep)

    async def go() -> list[float]:
        times: list[float] = []
        for _ in range(101):
            await pacer.wait()
            times.append(now[0])
        return times

    times = asyncio.run(go())
    assert times[0] == pytest.approx(0.0)
    assert times[1] == pytest.approx(0.6)
    assert times[100] == pytest.approx(60.0)
    assert sum(1 for t in times if t < 60.0) == 100
    assert sleeps[:2] == [pytest.approx(0.6), pytest.approx(0.6)]

    # After an idle gap the pacer does not sleep and only spaces the next request.
    sleeps.clear()
    now[0] = 500.0
    asyncio.run(pacer.wait())
    assert sleeps == []
    assert pacer.interval == pytest.approx(0.6)

    # Zero disables pacing (fixture/tests only).
    unpaced = mod.RequestPacer(0.0, clock=lambda: 0.0, sleep=fake_sleep)
    assert unpaced.interval == 0.0


async def test_paced_api_retries_rate_limit_with_exponential_backoff(tmp_path: Path) -> None:
    mod = load_script()
    write_auth(tmp_path / "tiddl", token="TOKEN-RETRY")
    auth = TidalAuth(tmp_path / "tiddl")
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    async with httpx.AsyncClient() as http:
        api = mod.PacedTidalApi(
            auth,
            http,
            pacer=mod.RequestPacer(0.0),
            max_retries=2,
            backoff_seconds=30.0,
            sleep=fake_sleep,
        )
        with respx.mock(assert_all_called=True) as mock:
            route = mock.get(f"{API_V1}/search").mock(
                side_effect=[
                    httpx.Response(429),
                    httpx.Response(429),
                    httpx.Response(
                        200,
                        json={
                            "tracks": {
                                "items": [
                                    {
                                        "id": 111,
                                        "title": "Fake Song",
                                        "duration": 200,
                                        "isrc": "TIDALISRC",
                                        "artist": {"name": "Fake Artist"},
                                        "artists": [{"name": "Fake Artist"}],
                                        "album": {"title": "Album"},
                                    }
                                ]
                            }
                        },
                    ),
                ]
            )
            tracks = await api.search("Fake Song", limit=1)
    assert [t.id for t in tracks] == ["111"]
    assert route.call_count == 3
    assert sleeps == [30.0, 60.0]


async def test_paced_api_gives_up_after_max_retries(tmp_path: Path) -> None:
    mod = load_script()
    write_auth(tmp_path / "tiddl", token="TOKEN-RETRY")
    auth = TidalAuth(tmp_path / "tiddl")
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    async with httpx.AsyncClient() as http:
        api = mod.PacedTidalApi(
            auth,
            http,
            pacer=mod.RequestPacer(0.0),
            max_retries=2,
            backoff_seconds=30.0,
            sleep=fake_sleep,
        )
        with respx.mock(assert_all_called=True) as mock:
            route = mock.get(f"{API_V1}/search").mock(return_value=httpx.Response(429))
            with pytest.raises(TidalRateLimited):
                await api.search("Fake Song")
    assert route.call_count == 3
    assert sleeps == [30.0, 60.0]


async def test_paced_api_does_not_retry_auth_failure(tmp_path: Path) -> None:
    mod = load_script()
    write_auth(tmp_path / "tiddl", token="TOKEN-AUTH")
    auth = TidalAuth(tmp_path / "tiddl")
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    async with httpx.AsyncClient() as http:
        api = mod.PacedTidalApi(
            auth,
            http,
            pacer=mod.RequestPacer(0.0),
            max_retries=3,
            backoff_seconds=30.0,
            sleep=fake_sleep,
        )
        with respx.mock(assert_all_called=True) as mock:
            route = mock.get(f"{API_V1}/search").mock(return_value=httpx.Response(401))
            with pytest.raises(TidalUnauthorized):
                await api.search("Fake Song")
    assert route.call_count == 1
    assert sleeps == []


async def test_paced_api_paces_every_underlying_request(tmp_path: Path) -> None:
    mod = load_script()
    write_auth(tmp_path / "tiddl", token="TOKEN-PACED")
    auth = TidalAuth(tmp_path / "tiddl")

    class SpyPacer:
        def __init__(self) -> None:
            self.waits = 0

        async def wait(self) -> None:
            self.waits += 1

    pacer = SpyPacer()
    async with httpx.AsyncClient() as http:
        api = mod.PacedTidalApi(auth, http, pacer=pacer, max_retries=0)
        with respx.mock(assert_all_called=True) as mock:
            mock.get(f"{API_V2}/tracks").mock(
                return_value=httpx.Response(200, json={"data": [{"id": "111"}]})
            )
            mock.get(f"{API_V1}/tracks/111").mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "id": 111,
                        "title": "Fake Song",
                        "duration": 200,
                        "isrc": "TIDALISRC",
                        "artist": {"name": "Fake Artist"},
                        "artists": [{"name": "Fake Artist"}],
                        "album": {"title": "Album"},
                    },
                )
            )
            tracks = await api.by_isrc("TIDALISRC")
    assert [t.id for t in tracks] == ["111"]
    assert pacer.waits == 2
