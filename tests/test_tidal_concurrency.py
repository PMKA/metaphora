"""Concurrent Tidal downloads: limit, isolation, shared hourly cap and shared pause."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from metaphora.db.engine import Database, DbKeyValueStore
from metaphora.db.tables import Download
from tests.test_tidal_downloads import add_track, make_env, row
from tests.tidal_helpers import FakeApi, make_tagged_flac, make_track, tidal_track, wait_for

N = 4


def multi_api(n: int = N) -> FakeApi:
    return FakeApi(
        by_isrc={
            f"ISRC{i}": [tidal_track(str(1000 + i), duration_s=0, isrc=f"ISRC{i}")]
            for i in range(n)
        }
    )


async def seed(db: Database, n: int = N) -> list[str]:
    ids = [f"t{i}" for i in range(n)]
    for i, sid in enumerate(ids):
        await add_track(db, make_track(sid, isrc=f"ISRC{i}", duration_ms=100))
    return ids


def make_goods(tmp_path: Path, n: int = N) -> Path:
    """One tagged FLAC per Tidal id (the stand-in tiddl copies the one for its URL)."""
    goods = tmp_path / "goods"
    for i in range(n):
        make_tagged_flac(goods / f"{1000 + i}.flac", isrc=f"ISRC{i}")
    return goods


COPY_BY_URL = 'for a in "$@"; do last="$a"; done\ntid="${last##*/}"\n'


def overlap_script(markers: Path, goods: Path, sleep: str = "0.6") -> str:
    """tiddl stand-in recording peak overlap, its work dir and TIDDL_PATH."""
    return (
        f"m='{markers}'\n"
        'touch "$m/running.$$"\n'
        "n=$(ls \"$m\" | grep -c '^running')\n"
        'old=$(cat "$m/max" 2>/dev/null || echo 0)\n'
        '[ "$n" -gt "$old" ] && echo "$n" > "$m/max"\n'
        'echo "$dir" >> "$m/dirs"\n'
        'echo "$TIDDL_PATH" >> "$m/homes"\n'
        'ls "$TIDDL_PATH" | tr "\\n" " " >> "$m/home_files"\n'
        f"sleep {sleep}\n"
        'rm -f "$m/running.$$"\n'
        + COPY_BY_URL
        + f"cp '{goods}'/$tid.flac \"$dir/Fake Artist - Fake Song.flac\"\n"
    )


async def run_pool(
    db: Database, tmp_path: Path, *, concurrency: int, sleep: str = "0.6", **overrides: object
) -> tuple[Path, list[str]]:
    markers = tmp_path / "markers"
    markers.mkdir()
    good = make_goods(tmp_path)
    ids = await seed(db)
    dl, _s, fetcher = await make_env(
        db,
        tmp_path,
        api=multi_api(),
        tiddl_body=overlap_script(markers, good, sleep),
        tiddl_good=make_tagged_flac(tmp_path / "unused.flac", isrc="X"),
        spotify_download_enabled=False,
        tidal_concurrency=concurrency,
        **overrides,
    )
    await dl.set_workers(3)
    assert await dl.enqueue(ids) == N
    await dl.start()
    for sid in ids:
        await wait_for(db, sid, "done", source="tidal", timeout=30)
    await dl.stop()
    await fetcher.close()
    return markers, ids


async def test_tidal_runs_up_to_the_configured_concurrency(tmp_path: Path, db: Database) -> None:
    markers, _ids = await run_pool(db, tmp_path, concurrency=2)
    assert int((markers / "max").read_text().strip()) == 2


async def test_tidal_concurrency_one_stays_serial(tmp_path: Path, db: Database) -> None:
    markers, _ids = await run_pool(db, tmp_path, concurrency=1, sleep="0.3")
    assert int((markers / "max").read_text().strip()) == 1


async def test_concurrent_jobs_get_their_own_work_and_tiddl_dirs(
    tmp_path: Path, db: Database
) -> None:
    markers, ids = await run_pool(db, tmp_path, concurrency=3)
    dirs = (markers / "dirs").read_text().split()
    homes = (markers / "homes").read_text().split()
    assert len(dirs) == len(set(dirs)) == len(ids)
    assert len(homes) == len(set(homes)) == len(ids)
    assert all(h != str(tmp_path / "tiddl") for h in homes)
    # The session files are shared by link, so auth stays in one place.
    assert "auth.json" in (markers / "home_files").read_text()
    # No job leaves a work dir behind.
    work = tmp_path / "inbox" / ".tidal-work"
    assert not work.exists() or list(work.iterdir()) == []
    # Every job claimed once.
    async with db.session() as s:
        rows = [await s.get(Download, (sid, "tidal")) for sid in ids]
    assert {r.provider_id for r in rows if r} == {str(1000 + i) for i in range(N)}


async def test_hourly_cap_is_shared_by_all_tidal_workers(tmp_path: Path, db: Database) -> None:
    markers = tmp_path / "markers"
    markers.mkdir()
    good = make_goods(tmp_path)
    ids = await seed(db)
    dl, _s, fetcher = await make_env(
        db,
        tmp_path,
        api=multi_api(),
        tiddl_body=overlap_script(markers, good, "0.3"),
        tiddl_good=make_tagged_flac(tmp_path / "unused.flac", isrc="X"),
        spotify_download_enabled=False,
        tidal_concurrency=3,
        tidal_hourly_cap=2,
    )
    await dl.set_workers(3)
    assert await dl.enqueue(ids) == N
    await dl.start()
    await asyncio.sleep(2.5)
    await dl.stop()
    await fetcher.close()
    async with db.session() as s:
        rows = [await s.get(Download, (sid, "tidal")) for sid in ids]
    done = [r for r in rows if r and r.status == "done"]
    queued = [r for r in rows if r and r.status == "queued"]
    assert len(done) == 2 and len(queued) == N - 2
    assert len((markers / "dirs").read_text().split()) == 2


async def test_simultaneous_rate_limits_pause_once_and_requeue_every_job(
    tmp_path: Path, db: Database
) -> None:
    ids = await seed(db, 3)
    dl, _s, fetcher = await make_env(
        db,
        tmp_path,
        api=multi_api(3),
        tiddl_body="sleep 0.5\necho 'API Error: Too many requests, 429/0' >&2\nexit 1\n",
        spotify_download_enabled=False,
        tidal_concurrency=3,
    )
    await dl.set_workers(3)
    assert await dl.enqueue(ids) == 3
    await dl.start()
    # Wait until all three hit the throttle and were put back with a pause note.
    for _ in range(100):
        async with db.session() as s:
            notes = [(await s.get(Download, (sid, "tidal"))).error for sid in ids]  # type: ignore[union-attr]
        async with db.session() as s:
            states = [(await s.get(Download, (sid, "tidal"))).status for sid in ids]  # type: ignore[union-attr]
        if all(n for n in notes) and states == ["queued"] * 3:
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail(f"jobs not all rate limited: {notes}")
    await dl.stop()
    store = DbKeyValueStore(db, prefix="dl:")
    assert await store.get("tidal:pause_streak") == "1"  # three hits, one step
    assert await dl.paused_until("tidal") is not None
    # Every job that hit the throttle is requeued behind the shared pause, none lost.
    rows = [await row(db, sid, "tidal") for sid in ids]
    assert [r.status if r else None for r in rows] == ["queued"] * 3
    await fetcher.close()


async def test_concurrency_setting_is_clamped_and_persisted(tmp_path: Path, db: Database) -> None:
    dl, _s, fetcher = await make_env(db, tmp_path, api=FakeApi())
    assert await dl.current_tidal_concurrency() == 2  # default
    await dl.set_tidal_concurrency(1)
    assert await dl.current_tidal_concurrency() == 1
    await dl.set_tidal_concurrency(99)
    assert await dl.current_tidal_concurrency() == dl.MAX_WORKERS
    await dl.set_tidal_concurrency(0)
    assert await dl.current_tidal_concurrency() == 1
    await fetcher.close()


async def test_two_tracks_matching_one_tidal_id_download_once(tmp_path: Path, db: Database) -> None:
    markers = tmp_path / "markers"
    markers.mkdir()
    goods = make_goods(tmp_path, 1)
    await add_track(db, make_track("a", isrc="ISRC0", duration_ms=100))
    await add_track(db, make_track("b", isrc="ISRC0", duration_ms=100))
    dl, _s, fetcher = await make_env(
        db,
        tmp_path,
        api=multi_api(1),
        tiddl_body=overlap_script(markers, goods, "0.5"),
        tiddl_good=make_tagged_flac(tmp_path / "unused.flac", isrc="X"),
        spotify_download_enabled=False,
        tidal_concurrency=2,
    )
    await dl.set_workers(2)
    assert await dl.enqueue(["a", "b"]) == 2
    await dl.start()
    for _ in range(150):
        rows = [await row(db, sid, "tidal") for sid in ("a", "b")]
        if all(r and r.status in ("done", "skipped") for r in rows):
            break
        await asyncio.sleep(0.1)
    await dl.stop()
    await fetcher.close()
    assert sorted(r.status for r in rows if r) == ["done", "skipped"]
    assert len((markers / "dirs").read_text().split()) == 1
