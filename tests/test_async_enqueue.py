"""Bulk POST /api/downloads answers 202 at once and queues in the background.

A 4,604-track Missing list took 113 s synchronously (one Navidrome search per track,
and Navidrome serves ~50 searches/s whatever the concurrency), past a proxy's 60 s
timeout. Big lists now return a job id; the work and its progress live in a task.
"""

from __future__ import annotations

import time
from pathlib import Path

from sqlalchemy import select

from metaphora.acquire.download import LIBRARY_CHECK_INLINE_MAX, Downloader
from metaphora.api.routes import ASYNC_ENQUEUE_MIN
from metaphora.db.engine import Database
from metaphora.db.tables import Download, Track
from tests.test_api import make_app, setup_and_login
from tests.test_batch_enqueue import bulk_track, count_downloads
from tests.test_downloads import make_settings
from tests.test_matches_api import _app, _insert_track


def _wait_job(client: object, job_id: str, timeout: float = 20.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while True:
        body = client.get(f"/api/downloads/enqueue/{job_id}").json()  # type: ignore[attr-defined]
        if body["status"] != "running" or time.monotonic() > deadline:
            return body  # type: ignore[no-any-return]
        time.sleep(0.05)


def _seed(tmp_path: Path, n: int) -> None:
    for i in range(n):
        _insert_track(tmp_path / "metaphora.db", f"b{i:05d}")


def test_big_post_is_202_with_job_and_progress_completes(tmp_path: Path) -> None:
    total = ASYNC_ENQUEUE_MIN + 50
    with _app(tmp_path) as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        headers = {"X-CSRF-Token": csrf}
        _seed(tmp_path, total)
        ids = [f"b{i:05d}" for i in range(total)]
        started = time.perf_counter()
        res = client.post("/api/downloads", json={"track_ids": ids}, headers=headers)
        assert res.status_code == 202, res.text
        assert time.perf_counter() - started < 2.0
        body = res.json()
        assert body["job_id"] and body["total"] == total and body["queued"] == 0
        done = _wait_job(client, body["job_id"])
        assert done["status"] == "done", done
        assert done["processed"] == total and done["queued"] == total
        assert done["result"]["queued"] == total  # type: ignore[index]
        assert len(client.get("/api/downloads").json()) == total
        # A second run of the same list adds nothing (one track, one job).
        again = client.post("/api/downloads", json={"track_ids": ids}, headers=headers).json()
        second = _wait_job(client, again["job_id"])
        assert second["status"] == "done" and second["result"]["queued"] == 0  # type: ignore[index]
        assert len(client.get("/api/downloads").json()) == total


def test_small_post_stays_inline(tmp_path: Path) -> None:
    with _app(tmp_path) as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        _seed(tmp_path, 3)
        res = client.post(
            "/api/downloads",
            json={"track_ids": ["b00000", "b00001", "b00002"]},
            headers={"X-CSRF-Token": csrf},
        )
        assert res.status_code == 202
        assert res.json()["queued"] == 3 and res.json()["job_id"] is None


def test_failed_job_reports_an_error(tmp_path: Path) -> None:
    total = ASYNC_ENQUEUE_MIN + 5
    with _app(tmp_path) as client:
        csrf = str(setup_and_login(client)["csrf_token"])
        _seed(tmp_path, total)
        dl = client.app.state.services.downloader

        async def boom(*args: object, **kwargs: object) -> int:
            raise RuntimeError("disk exploded")

        dl.enqueue = boom
        res = client.post(
            "/api/downloads",
            json={"track_ids": [f"b{i:05d}" for i in range(total)]},
            headers={"X-CSRF-Token": csrf},
        )
        assert res.status_code == 202
        done = _wait_job(client, res.json()["job_id"])
        assert done["status"] == "failed"
        assert "disk exploded" in str(done["error"])
        assert done["result"] is None


def test_unknown_job_is_404(tmp_path: Path) -> None:
    with make_app(tmp_path, inbox_dir=tmp_path / "i", library_dir=tmp_path / "l") as client:
        setup_and_login(client)
        assert client.get("/api/downloads/enqueue/nope").status_code == 404


async def test_progress_callback_and_library_check_skip(db: Database, tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    total = 1200
    async with db.session() as s:
        s.add_all([bulk_track(i) for i in range(total)])
    checks = 0

    async def library_has(track: Track) -> bool:
        nonlocal checks
        checks += 1
        return True

    dl = Downloader(db, settings, library_has=library_has)
    ids = [f"t{i:05d}" for i in range(total)]
    seen: list[tuple[int, int]] = []
    queued = await dl.enqueue(
        ids, check_library=False, progress=lambda done, added: seen.append((done, added))
    )
    assert checks == 0 and queued == total
    assert [d for d, _ in seen] == [500, 1000, 1200]
    assert seen[-1] == (total, total)
    assert await count_downloads(db) == total


async def test_inline_threshold_still_checks_the_library(db: Database, tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    async with db.session() as s:
        s.add_all([bulk_track(i) for i in range(5)])

    async def library_has(track: Track) -> bool:
        return track.source_id == "t00000"

    dl = Downloader(db, settings, library_has=library_has)
    assert LIBRARY_CHECK_INLINE_MAX >= 5
    assert await dl.enqueue([f"t{i:05d}" for i in range(5)]) == 4


async def test_worker_skips_a_spotify_job_already_in_the_library(
    db: Database, tmp_path: Path
) -> None:
    """With the enqueue-time check skipped, the worker is the dedupe gate."""
    settings = make_settings(tmp_path)
    async with db.session() as s:
        s.add(bulk_track(1))

    async def library_has(track: Track) -> bool:
        return True

    dl = Downloader(db, settings, library_has=library_has)
    assert await dl.enqueue(["t00001"], check_library=False) == 1
    async with db.session() as s:
        job = (await s.scalars(select(Download))).one()
    await dl._run_job(job)
    async with db.session() as s:
        row = (await s.scalars(select(Download))).one()
    assert row.status == "skipped" and "library" in row.error.lower()


async def test_repost_does_not_requeue_rows_the_worker_skipped_as_in_library(
    db: Database, tmp_path: Path
) -> None:
    settings = make_settings(tmp_path)
    async with db.session() as s:
        s.add(bulk_track(1))

    async def library_has(track: Track) -> bool:
        return True

    dl = Downloader(db, settings, library_has=library_has)
    assert await dl.enqueue(["t00001"], check_library=False) == 1
    async with db.session() as s:
        job = (await s.scalars(select(Download))).one()
    await dl._run_job(job)
    assert await dl.enqueue(["t00001"], check_library=False) == 0
    async with db.session() as s:
        row = (await s.scalars(select(Download))).one()
    assert row.status == "skipped"
