"""Bulk enqueue: thousands of tracks in one POST /api/downloads must be batched.

The Missing list can hold ~5,000 tracks; enqueueing them row by row (one
selected Download row and one library check per track) took ~77 s and held the
SQLite write lock long enough for a concurrent sync to fail with
'database is locked'.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from sqlalchemy import func, select

from metaphora.acquire.download import ENQUEUE_CHUNK, LIBRARY_CHECK_CONCURRENCY, Downloader
from metaphora.db.engine import Database
from metaphora.db.tables import Download, Track
from tests.test_downloads import make_settings


def bulk_track(i: int, **overrides: object) -> Track:
    values: dict[str, object] = {
        "source_id": f"t{i:05d}",
        "title": f"Song {i}",
        "artists": ["Band"],
        "url": f"https://open.spotify.com/track/t{i:05d}",
    }
    values.update(overrides)
    return Track(**values)  # type: ignore[arg-type]


async def count_downloads(db: Database) -> int:
    async with db.session() as s:
        return int(await s.scalar(select(func.count()).select_from(Download)) or 0)


async def test_enqueue_5000_tracks_is_batched_and_fast(db: Database, tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    total = 5000
    async with db.session() as s:
        s.add_all([bulk_track(i) for i in range(total)])

    active = 0
    peak = 0
    checks = 0

    async def library_has(track: Track) -> bool:
        nonlocal active, peak, checks
        checks += 1
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.01)  # about one Navidrome search3 round trip
            return int(track.source_id[1:]) % 100 == 0  # one in a hundred already in the library
        finally:
            active -= 1

    dl = Downloader(db, settings, library_has=library_has)
    ids = [f"t{i:05d}" for i in range(total)]
    started = time.perf_counter()
    queued = await dl.enqueue(ids)
    elapsed = time.perf_counter() - started
    assert queued == total - total // 100
    assert checks == total
    # The library checks ran concurrently, not one after another.
    assert 1 < peak <= LIBRARY_CHECK_CONCURRENCY
    # One commit per chunk, not one transaction holding the lock for the whole request.
    assert elapsed < 5.0, f"enqueue of {total} tracks took {elapsed:.1f}s"
    assert await count_downloads(db) == queued


async def test_enqueue_chunks_keep_the_skip_and_retry_rules(db: Database, tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    total = ENQUEUE_CHUNK * 2 + 10
    async with db.session() as s:
        s.add_all([bulk_track(i) for i in range(total)])
        # Existing rows spread across chunk boundaries, each in a state enqueue must respect.
        s.add(
            Download(source_id="t00000", source="spotify", url="u", title="Song 0", status="done")
        )
        s.add(
            Download(
                source_id="t00010",
                source="spotify",
                url="u",
                title="Song 10",
                status="no_flac",
                error="no flac",
            )
        )
        s.add(
            Download(
                source_id="t00500",
                source="spotify",
                url="u",
                title="Song 500",
                status="queued",
            )
        )
        s.add(
            Download(
                source_id="t01000",
                source="spotify",
                url="u",
                title="Song 1000",
                status="failed",
                error="download error",
            )
        )

    checked: list[str] = []

    async def library_has(track: Track) -> bool:
        checked.append(track.source_id)
        return track.source_id == "t01001"

    dl = Downloader(db, settings, library_has=library_has)
    ids = [f"t{i:05d}" for i in range(total)]
    queued = await dl.enqueue(ids)

    # Skipped: t00000 (done), t00010 (refused no_flac for the only eligible source),
    # t00500 (already queued), t01001 (found in the library). Everything else is queued.
    assert queued == total - 4
    assert "t00000" not in checked  # already active: never library-checked
    assert "t00500" not in checked  # already queued: never library-checked
    assert "t01001" in checked
    async with db.session() as s:
        reset = await s.get(Download, ("t01000", "spotify"))
        assert reset is not None and reset.status == "queued" and reset.error == ""
        assert await s.get(Download, ("t01001", "spotify")) is None
    # Every track has a row except the one that was already in the library.
    assert await count_downloads(db) == total - 1


async def test_enqueue_retry_resets_a_failed_row_across_chunks(
    db: Database, tmp_path: Path
) -> None:
    settings = make_settings(tmp_path)
    async with db.session() as s:
        for i in range(ENQUEUE_CHUNK + 5):
            s.add(bulk_track(i))
        s.add(
            Download(
                source_id=f"t{ENQUEUE_CHUNK:05d}",
                source="spotify",
                url="u",
                title="old",
                status="failed",
                error="download error",
            )
        )
    checked: list[str] = []

    async def library_has(track: Track) -> bool:
        checked.append(track.source_id)
        return False

    dl = Downloader(db, settings, library_has=library_has)
    ids = [f"t{i:05d}" for i in range(ENQUEUE_CHUNK + 5)]
    queued = await dl.enqueue(ids, retry=True, retry_source="spotify")
    # Every track was queued fresh (no rows) or reset once (the failed row).
    assert queued == ENQUEUE_CHUNK + 5
    async with db.session() as s:
        row = await s.get(Download, (f"t{ENQUEUE_CHUNK:05d}", "spotify"))
        assert row is not None and row.status == "queued" and row.error == ""
    assert await count_downloads(db) == ENQUEUE_CHUNK + 5


async def test_enqueue_skips_library_check_for_matched_tracks(db: Database, tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    async with db.session() as s:
        s.add(bulk_track(1, target_id="nd1"))  # already matched in the library
        s.add(bulk_track(2))
        s.add(bulk_track(3, url=None))  # no source link to download from
    checked: list[str] = []

    async def library_has(track: Track) -> bool:
        checked.append(track.source_id)
        return False

    dl = Downloader(db, settings, library_has=library_has)
    queued = await dl.enqueue(["t00001", "t00002", "t00003"])
    assert queued == 1
    assert checked == ["t00002"]


async def test_enqueue_skips_library_check_when_no_source_is_eligible(
    db: Database, tmp_path: Path
) -> None:
    settings = make_settings(tmp_path)
    async with db.session() as s:
        s.add_all([bulk_track(i) for i in range(3)])
    checked: list[str] = []

    async def library_has(track: Track) -> bool:
        checked.append(track.source_id)
        return False

    dl = Downloader(db, settings, library_has=library_has)
    await dl.set_source_enabled("spotify", False)
    await dl.set_source_enabled("tidal", False)
    assert await dl.eligible_sources() == []
    assert await dl.enqueue(["t00000", "t00001", "t00002"]) == 0
    assert checked == []  # nothing could be queued, so no library round trips


async def test_enqueue_library_check_failure_still_queues(db: Database, tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    async with db.session() as s:
        s.add(bulk_track(1))

    async def library_has(track: Track) -> bool:
        raise RuntimeError("navidrome down")

    dl = Downloader(db, settings, library_has=library_has)
    assert await dl.enqueue(["t00001"]) == 1


async def test_enqueue_respects_limit_and_dedupes_ids(db: Database, tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    async with db.session() as s:
        s.add_all([bulk_track(i) for i in range(ENQUEUE_CHUNK + 20)])
    added_out: list[str] = []
    dl = Downloader(db, settings)
    ids = [f"t{i:05d}" for i in range(ENQUEUE_CHUNK + 20)]
    queued = await dl.enqueue([*ids, *ids[:10]], limit=ENQUEUE_CHUNK, added_out=added_out)
    assert queued == ENQUEUE_CHUNK
    assert len(added_out) == ENQUEUE_CHUNK
    assert len(set(added_out)) == ENQUEUE_CHUNK
    assert await count_downloads(db) == ENQUEUE_CHUNK


async def test_enqueue_retries_a_chunk_when_a_concurrent_writer_wins(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import IntegrityError, OperationalError

    settings = make_settings(tmp_path)
    total = ENQUEUE_CHUNK + 3
    async with db.session() as s:
        s.add_all([bulk_track(i) for i in range(total)])

    dl = Downloader(db, settings)
    real = dl._write_chunk  # type: ignore[attr-defined]
    calls = 0

    async def flaky(*args: object, **kwargs: object) -> tuple[int, list[str]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OperationalError("INSERT INTO downloads", {}, Exception("database is locked"))
        if calls == 2:
            raise IntegrityError("INSERT INTO downloads", {}, Exception("UNIQUE constraint failed"))
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(dl, "_write_chunk", flaky)
    monkeypatch.setattr("metaphora.acquire.download.ENQUEUE_RETRY_DELAY", 0.001)
    added_out: list[str] = []
    ids = [f"t{i:05d}" for i in range(total)]
    queued = await dl.enqueue(ids, added_out=added_out)
    # Each chunk is attempted until its write commits; nothing is counted twice.
    assert calls == 4
    assert queued == total
    assert len(added_out) == total == len(set(added_out))
    assert await count_downloads(db) == total


async def test_enqueue_counts_nothing_when_a_chunk_write_keeps_failing(
    db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    settings = make_settings(tmp_path)
    async with db.session() as s:
        s.add_all([bulk_track(i) for i in range(3)])

    dl = Downloader(db, settings)

    async def always_locked(*_args: object, **_kwargs: object) -> tuple[int, list[str]]:
        raise OperationalError("INSERT INTO downloads", {}, Exception("database is locked"))

    monkeypatch.setattr(dl, "_write_chunk", always_locked)
    monkeypatch.setattr("metaphora.acquire.download.ENQUEUE_RETRY_DELAY", 0.001)
    monkeypatch.setattr("metaphora.acquire.download.ENQUEUE_RETRIES", 2)
    added_out: list[str] = []
    with pytest.raises(OperationalError):
        await dl.enqueue(["t00000", "t00001", "t00002"], added_out=added_out)
    assert added_out == []
    assert await count_downloads(db) == 0
