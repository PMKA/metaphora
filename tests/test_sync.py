from dataclasses import replace
from pathlib import Path
from typing import ClassVar

import pytest
from sqlalchemy import select

from metaphora.core.models import LibraryTrack, SourceTrack
from metaphora.core.sync import SyncEngine
from metaphora.db.engine import Database
from metaphora.db.tables import Override, Playlist, Run, Track
from tests.conftest import FakeSource, FakeTarget


def st(sid: str, title: str, artist: str = "Band", ms: int = 200_000) -> SourceTrack:
    return SourceTrack(sid, title, (artist,), "Album", ms)


def lt(tid: str, title: str, artist: str = "Band") -> LibraryTrack:
    return LibraryTrack(tid, title, artist, (artist,), "Album", artist, 200)


async def test_creates_then_updates_idempotently(db: Database) -> None:
    source = FakeSource()
    source.add("p1", "Road Trip", [st("s1", "One"), st("s2", "Missing"), st("s3", "Two")], "u1")
    target = FakeTarget([lt("a", "One"), lt("b", "Two")])
    engine = SyncEngine(db, source, target)

    await engine.run()
    assert list(target.playlists) == ["nd1"]
    assert target.playlists["nd1"].track_ids == ("a", "b")
    assert target.playlists["nd1"].name == "Road Trip"
    assert target.comments["nd1"].startswith("desc\n\nSynced from Spotify")
    assert target.covers["nd1"] == b"img:u1"

    target.calls.clear()
    await engine.run()
    assert target.calls == []  # nothing changed, nothing written

    async with db.session() as s:
        p = await s.get(Playlist, "p1")
        assert p and p.matched == 2 and p.total == 3 and p.target_id == "nd1"
        missing = await s.get(Track, "s2")
        assert missing and missing.target_id is None
        runs = (await s.scalars(select(Run))).all()
        assert [r.status for r in runs] == ["ok", "ok"]


async def test_library_growth_and_order_change(db: Database) -> None:
    source = FakeSource()
    source.add("p1", "Mix", [st("s1", "One"), st("s2", "Two")])
    target = FakeTarget([lt("a", "One")])
    engine = SyncEngine(db, source, target)
    await engine.run()
    target.tracks.append(lt("b", "Two"))
    source.playlists["p1"].tracks.reverse()
    # Spotify changes a playlist's snapshot id whenever it is edited or reordered.
    pl = source.playlists["p1"]
    pl.summary = replace(pl.summary, snapshot="snap2")
    await engine.run()
    assert target.playlists["nd1"].track_ids == ("b", "a")


async def test_recreates_deleted_playlist_and_new_cover(db: Database) -> None:
    source = FakeSource()
    source.add("p1", "Mix", [st("s1", "One")], "u1")
    target = FakeTarget([lt("a", "One")])
    engine = SyncEngine(db, source, target)
    await engine.run()
    del target.playlists["nd1"]
    source.add("p1", "Mix", [st("s1", "One")], "u2")
    await engine.run()
    assert "nd2" in target.playlists and target.covers["nd2"] == b"img:u2"


async def test_overrides_and_ignored(db: Database) -> None:
    source = FakeSource()
    source.add("p1", "Mix", [st("s1", "Nope"), st("s2", "Skip me")])
    target = FakeTarget([lt("a", "Something else", "Other")])
    engine = SyncEngine(db, source, target)
    async with db.session() as s:
        s.add(Override(source_id="s1", target_id="a"))
        s.add(Override(source_id="s2", ignored=True))
    await engine.run()
    assert target.playlists["nd1"].track_ids == ("a",)


async def test_disabled_playlist_skipped_and_errors_isolated(db: Database) -> None:
    source = FakeSource()
    source.add("p1", "Good", [st("s1", "One")])
    source.add("p2", "Bad", [st("s2", "One")])
    target = FakeTarget([lt("a", "One")])
    engine = SyncEngine(db, source, target)
    await engine.refresh_playlists()

    async def boom(summary):  # type: ignore[no-untyped-def]
        if summary.source_id == "p2":
            raise RuntimeError("kaboom")
        return source.playlists[summary.source_id]

    source.get_playlist = boom  # type: ignore[method-assign]
    run_id = await engine.run()
    async with db.session() as s:
        run = await s.get(Run, run_id)
        assert run and run.status == "partial" and run.errors == 1
        bad = await s.get(Playlist, "p2")
        assert bad and bad.status == "error"
        bad.enabled = False
    run_id = await engine.run()
    async with db.session() as s:
        run = await s.get(Run, run_id)
        assert run and run.status == "ok" and run.playlists == 1


async def test_stores_and_fills_track_enrichment_fields(db: Database) -> None:
    source = FakeSource()
    source.add(
        "p1",
        "Mix",
        [
            SourceTrack(
                "s1",
                "One",
                ("Band",),
                "Album",
                200_000,
                "ISRC1",
                6,
                1,
                album_artist="Album Artist",
                album_date="2019-03-01",
                album_total=13,
            ),
            SourceTrack(
                "s2",
                "Two",
                ("Band",),
                "Album",
                200_000,
                "ISRC2",
                7,
                1,
                album_artist="Album Artist",
                album_date="2019-03-01",
                album_total=13,
            ),
        ],
    )
    target = FakeTarget([lt("a", "One"), lt("b", "Two")])
    async with db.session() as s:
        # An existing row from before the new columns existed fills in on the next sync.
        s.add(Track(source_id="s1", title="One", artists=["Band"], album="Album"))
    await SyncEngine(db, source, target).run()
    async with db.session() as s:
        for sid in ("s1", "s2"):
            row = await s.get(Track, sid)
            assert row is not None
            assert row.track_number in (6, 7)
            assert row.disc_number == 1
            assert row.album_date == "2019-03-01"
            assert row.album_artist == "Album Artist"
            assert row.album_total == 13


async def test_single_playlist_sync_rematches_library_without_listing_all(db: Database) -> None:
    source = FakeSource()
    source.add("p1", "Mix", [st("s1", "One"), st("s2", "Two")])
    target = FakeTarget([lt("a", "One")])
    engine = SyncEngine(db, source, target)
    await engine.run()
    assert target.playlists["nd1"].track_ids == ("a",)

    target.tracks.append(lt("b", "Two"))

    async def boom() -> list[object]:
        raise AssertionError("targeted sync should not list every playlist")

    source.list_playlists = boom  # type: ignore[method-assign]
    await engine.run(only={"p1"})
    assert target.playlists["nd1"].track_ids == ("a", "b")
    async with db.session() as s:
        row = await s.get(Track, "s2")
        assert row is not None and row.target_id == "b"
        p = await s.get(Playlist, "p1")
        assert p is not None and p.matched == 2


async def test_fresh_database_adopts_existing_playlist(db: Database, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from metaphora.db.engine import Database as Db
    from metaphora.db.engine import migrate

    source = FakeSource()
    source.add("p1", "Mix", [st("s1", "One")], "u1")
    target = FakeTarget([lt("a", "One")])
    await SyncEngine(db, source, target).run()
    other = tmp_path / "fresh.db"
    migrate(other)
    fresh = Db(other)
    try:
        await SyncEngine(fresh, source, target).run()
    finally:
        await fresh.close()
    assert list(target.playlists) == ["nd1"]


async def test_offline_rematch_makes_no_source_requests(db: Database) -> None:
    source = FakeSource()
    source.add("p1", "Mix", [st("s1", "One"), st("s2", "Two")])
    target = FakeTarget([lt("a", "One")])
    engine = SyncEngine(db, source, target)
    await engine.run()
    assert target.playlists["nd1"].track_ids == ("a",)

    async def forbidden(*_: object) -> None:
        raise AssertionError("the source must not be asked for anything")

    source.list_playlists = forbidden  # type: ignore[method-assign,assignment]
    source.get_playlist = forbidden  # type: ignore[method-assign,assignment]
    target.tracks.append(lt("b", "Two"))  # a download got filed
    run_id = await engine.run("import", {"p1"}, offline=True)
    assert target.playlists["nd1"].track_ids == ("a", "b")
    async with db.session() as s:
        run = await s.get(Run, run_id)
        assert run and run.status == "ok" and run.playlists == 1
        p = await s.get(Playlist, "p1")
        assert p and p.matched == 2 and p.status == "synced"


async def test_unchanged_snapshot_is_not_reread(db: Database) -> None:
    source = FakeSource()
    source.add("p1", "Mix", [st("s1", "One"), st("s2", "Two")])
    target = FakeTarget([lt("a", "One")])
    engine = SyncEngine(db, source, target)
    await engine.run()
    fetched: list[str] = []
    real = source.get_playlist

    async def counting(summary):  # type: ignore[no-untyped-def]
        fetched.append(summary.source_id)
        return await real(summary)

    source.get_playlist = counting  # type: ignore[method-assign]
    target.tracks.append(lt("b", "Two"))
    await engine.run()  # full run, snapshot unchanged
    assert fetched == []
    assert target.playlists["nd1"].track_ids == ("a", "b")
    await engine.run("manual", {"p1"})  # an explicit playlist sync always re-reads
    assert fetched == ["p1"]


async def test_rate_limit_sets_cooldown_and_falls_back_to_stored(db: Database) -> None:
    from metaphora.core.http import HttpError

    source = FakeSource()
    source.add("p1", "Mix", [st("s1", "One"), st("s2", "Two")])
    target = FakeTarget([lt("a", "One")])
    engine = SyncEngine(db, source, target)
    await engine.run()

    async def limited(summary):  # type: ignore[no-untyped-def]
        raise HttpError("Spotify 429: slow down", 429, 7200)

    source.get_playlist = limited  # type: ignore[method-assign]
    target.tracks.append(lt("b", "Two"))
    run_id = await engine.run("manual", {"p1"})
    until = await engine.cooldown_until()
    assert until is not None
    async with db.session() as s:
        run = await s.get(Run, run_id)
        assert run and run.status == "ok" and run.errors == 0
        p = await s.get(Playlist, "p1")
        assert p and p.status == "synced" and p.matched == 2
    assert target.playlists["nd1"].track_ids == ("a", "b")

    async def forbidden() -> None:
        raise AssertionError("must not ask the source while cooling down")

    source.list_playlists = forbidden  # type: ignore[method-assign,assignment]
    target.tracks.append(lt("c", "Three"))
    source.playlists["p1"].tracks.append(st("s3", "Three"))
    await engine.run()  # full run during the cooldown re-matches from stored tracks
    assert target.playlists["nd1"].track_ids == ("a", "b")


async def test_offline_rematch_does_not_fetch_covers(db: Database) -> None:
    source = FakeSource()
    source.add("p1", "Mix", [st("s1", "One")], "u1")
    target = FakeTarget([lt("a", "One")])
    engine = SyncEngine(db, source, target)
    await engine.run()

    async def forbidden(summary):  # type: ignore[no-untyped-def]
        raise AssertionError("covers must not be fetched during an offline re-match")

    source.fetch_cover = forbidden  # type: ignore[method-assign]
    del target.playlists["nd1"]  # would normally trigger a recreate + cover upload
    run_id = await engine.run("import", offline=True)
    assert "nd2" in target.playlists
    async with db.session() as s:
        run = await s.get(Run, run_id)
        assert run and run.status == "ok" and run.errors == 0


async def test_cover_failure_does_not_fail_the_playlist(db: Database) -> None:
    source = FakeSource()
    source.add("p1", "Mix", [st("s1", "One")], "u1")
    target = FakeTarget([lt("a", "One")])

    async def boom(summary):  # type: ignore[no-untyped-def]
        raise RuntimeError("429 on images")

    source.fetch_cover = boom  # type: ignore[method-assign]
    engine = SyncEngine(db, source, target)
    run_id = await engine.run()
    async with db.session() as s:
        run = await s.get(Run, run_id)
        assert run and run.status == "ok" and run.errors == 0
        p = await s.get(Playlist, "p1")
        assert p and p.status == "synced"


async def test_operational_error_in_run_body_is_recorded_failed(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    source = FakeSource()
    source.add("p1", "Mix", [st("s1", "One")])
    target = FakeTarget([lt("a", "One")])
    engine = SyncEngine(db, source, target)

    async def locked(*_args: object, **_kwargs: object) -> None:
        raise OperationalError("UPDATE tracks", {}, Exception("database is locked"))

    monkeypatch.setattr(engine, "_run", locked)
    run_id = await engine.run()
    async with db.session() as s:
        run = await s.get(Run, run_id)
    assert run is not None
    assert run.status == "failed"
    assert run.error is not None and run.error.startswith("OperationalError")


async def test_run_finalize_retries_while_the_database_is_busy(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    source = FakeSource()
    source.add("p1", "Mix", [st("s1", "One")])
    target = FakeTarget([lt("a", "One")])
    engine = SyncEngine(db, source, target)
    real = engine._write_run_result
    calls = 0

    async def flaky(*args: object, **kwargs: object) -> None:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise OperationalError("UPDATE runs", {}, Exception("database is locked"))
        await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(engine, "_write_run_result", flaky)
    monkeypatch.setattr("metaphora.core.sync.FINALIZE_RETRY_DELAY", 0.01)
    run_id = await engine.run()
    async with db.session() as s:
        run = await s.get(Run, run_id)
    assert run is not None and run.status == "ok"
    assert calls == 3


async def test_finalize_gives_up_loudly_instead_of_leaving_the_run_running(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import OperationalError

    source = FakeSource()
    source.add("p1", "Mix", [st("s1", "One")])
    target = FakeTarget([lt("a", "One")])
    engine = SyncEngine(db, source, target)

    async def always_locked(*_args: object, **_kwargs: object) -> None:
        raise OperationalError("UPDATE runs", {}, Exception("database is locked"))

    monkeypatch.setattr(engine, "_write_run_result", always_locked)
    monkeypatch.setattr("metaphora.core.sync.FINALIZE_RETRY_DELAY", 0.01)
    monkeypatch.setattr("metaphora.core.sync.FINALIZE_RETRIES", 2)
    with pytest.raises(OperationalError):
        await engine.run()
    # The lock is released and no sync is left marked as running.
    assert engine.running is False
    assert engine.current_run is None


async def test_run_sync_marks_the_stuck_run_failed_when_its_task_dies(
    db: Database, tmp_path: Path
) -> None:
    from sqlalchemy.exc import OperationalError

    from metaphora.config import Settings
    from metaphora.services import Services

    class DyingEngine:
        running = True
        current_run: int | None = 84
        progress: ClassVar[dict[str, object]] = {}

        async def run(
            self, trigger: str, only: set[str] | None = None, offline: bool = False
        ) -> int:
            # The engine writes its 'running' row, then the final write fails because
            # the database is locked (run 84 on 2026-12-23).
            async with db.session() as s:
                run = Run(trigger=trigger, status="running")
                s.add(run)
                await s.flush()
                self.current_run = run.id
            self.running = False
            raise OperationalError("UPDATE runs", {}, Exception("database is locked"))

    svc = Services(Settings(data_dir=tmp_path, _env_file=None))  # type: ignore[call-arg]
    svc.db = db
    dying = DyingEngine()
    svc.engine = dying  # type: ignore[assignment]
    with pytest.raises(OperationalError):
        await svc.run_sync("manual")
    async with db.session() as s:
        row = await s.get(Run, dying.current_run or 0)
    assert row is not None
    assert row.status == "failed"
    assert row.error is not None and "OperationalError" in row.error
    assert row.finished_at is not None


async def test_run_sync_cleans_up_a_stale_running_row_on_the_next_sync(
    db: Database, tmp_path: Path
) -> None:
    from metaphora.config import Settings
    from metaphora.services import Services

    async with db.session() as s:
        stale = Run(trigger="manual", status="running")
        s.add(stale)
        await s.flush()
        stale_id = stale.id

    class DoneEngine:
        running = False
        current_run: int | None = None
        progress: ClassVar[dict[str, object]] = {}

        async def run(
            self, trigger: str, only: set[str] | None = None, offline: bool = False
        ) -> int:
            assert await self._no_running_rows(db) is False
            return 1

        @staticmethod
        async def _no_running_rows(db: Database) -> bool:
            async with db.session() as s:
                rows = (await s.scalars(select(Run).where(Run.status == "running"))).all()
            return len(rows) > 0

    svc = Services(Settings(data_dir=tmp_path, _env_file=None))  # type: ignore[call-arg]
    svc.db = db
    svc.engine = DoneEngine()  # type: ignore[assignment]
    assert await svc.run_sync("manual") == 1
    async with db.session() as s:
        row = await s.get(Run, stale_id)
    assert row is not None and row.status == "failed"
    assert row.error == "task ended without finishing"


async def test_orphaned_runs_are_left_alone_while_a_sync_is_running(
    db: Database, tmp_path: Path
) -> None:
    from metaphora.config import Settings
    from metaphora.services import Services

    async with db.session() as s:
        live = Run(trigger="manual", status="running")
        s.add(live)
        await s.flush()
        run_id = live.id

    class BusyEngine:
        running = True
        current_run: int | None = 84
        progress: ClassVar[dict[str, object]] = {}

    svc = Services(Settings(data_dir=tmp_path, _env_file=None))  # type: ignore[call-arg]
    svc.db = db
    svc.engine = BusyEngine()  # type: ignore[assignment]
    assert await svc.mark_orphaned_runs("task ended without finishing") == 0
    async with db.session() as s:
        row = await s.get(Run, run_id)
    assert row is not None and row.status == "running"
