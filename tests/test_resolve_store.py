"""Resolve store (DB rows), the background resolve runner and queueing matches."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select

from metaphora.acquire.download import Downloader
from metaphora.acquire.resolve_store import (
    RESOLVER_VERSION,
    ResolveRecord,
    ResolveRunner,
    current_ids,
    missing_queueable,
    queue_matches,
    reason_bucket,
    reason_label,
    record_from_outcome,
    upsert_record,
)
from metaphora.acquire.tidal import (
    ResolveOutcome,
    TidalError,
    TidalMatch,
    TidalRateLimited,
    TidalTrack,
    TidalUnauthorized,
)
from metaphora.db.engine import Database
from metaphora.db.tables import (
    Download,
    Override,
    Playlist,
    PlaylistTrack,
    ResolveResult,
    Track,
)
from tests.tidal_helpers import make_settings, tidal_track


def outcome_match(
    track: TidalTrack, *, method: str = "isrc", score: float = 100.0
) -> ResolveOutcome:
    return ResolveOutcome("matched", TidalMatch(track.id, method, score, track))


def outcome_refuse(reason: str = "different length", status: str = "no_match") -> ResolveOutcome:
    return ResolveOutcome(status, reason=reason)  # type: ignore[arg-type]


async def add_track(
    db: Database,
    source_id: str,
    *,
    title: str | None = None,
    playlist: str | None = "p1",
    enabled: bool = True,
    present: bool = True,
    url: str | None = "https://open.spotify.com/track/x",
    target_id: str | None = None,
    ignored: bool = False,
) -> None:
    async with db.session() as s:
        if playlist is not None:
            if await s.get(Playlist, playlist) is None:
                s.add(
                    Playlist(
                        source_id=playlist,
                        name=playlist,
                        enabled=enabled,
                        present=present,
                    )
                )
                await s.flush()
            count = len(
                (
                    await s.scalars(
                        select(PlaylistTrack).where(PlaylistTrack.playlist_id == playlist)
                    )
                ).all()
            )
            s.add(PlaylistTrack(playlist_id=playlist, position=count, track_id=source_id))
        s.add(
            Track(
                source_id=source_id,
                title=title or f"Song {source_id}",
                artists=["Fake Artist"],
                album="Album",
                duration_ms=200_000,
                isrc="SPOTIFYISRC",
                url=url,
                target_id=target_id,
            )
        )
        if ignored:
            s.add(Override(source_id=source_id, ignored=True))


async def resolve_rows(db: Database) -> dict[str, ResolveResult]:
    async with db.session() as s:
        rows = (await s.scalars(select(ResolveResult))).all()
    return {r.source_id: r for r in rows}


def test_reason_buckets_and_plain_english_labels() -> None:
    assert reason_bucket("only Dolby Atmos-only Tidal candidates") == "atmos_only"
    assert reason_bucket("only ISRC-conflicting Tidal candidates") == "isrc_conflict"
    assert reason_bucket("only ISRC-length-conflicting Tidal candidates") == "isrc_length_conflict"
    assert reason_bucket("different length") == "different length"
    assert reason_bucket("different artist") == "different artist"
    assert reason_bucket("different version") == "different version"
    assert reason_bucket("No Tidal search results") == "no_match"
    assert reason_bucket("no close match") == "no_match"
    assert reason_bucket("two close candidates") == "ambiguous"
    assert (
        reason_label("only Dolby Atmos-only Tidal candidates")
        == "Only Dolby Atmos versions on Tidal"
    )
    assert (
        reason_label("only ISRC-length-conflicting Tidal candidates")
        == "Same ISRC, different length"
    )
    assert (
        reason_label("only ISRC-conflicting Tidal candidates") == "ISRC points to a different track"
    )
    assert reason_label("different length") == "Closest match is a different length"
    assert reason_label("different artist") == "Closest match is by a different artist"
    assert reason_label("different version") == "Closest match is a different version"
    assert reason_label("No Tidal search results") == "No close match on Tidal"
    assert reason_label("") == ""
    assert reason_label("something new") == "something new"


def test_record_from_outcome_match_refuse_and_already_in_library() -> None:
    tidal = tidal_track("111", title="Tidal Song", duration_s=201, isrc="SPOTIFYISRC")
    now = datetime(2026, 12, 23, 10, tzinfo=UTC)
    rec = record_from_outcome("s1", outcome_match(tidal, method="fuzzy", score=93.4), now=now)
    assert rec is not None
    assert rec.source_id == "s1"
    assert rec.decision == "match"
    assert rec.method == "fuzzy" and rec.score == 93.4
    assert rec.tidal_id == "111"
    assert rec.tidal_title == "Tidal Song"
    assert rec.tidal_artist == "Fake Artist"
    assert rec.tidal_duration_s == 201
    assert rec.tidal_isrc == "SPOTIFYISRC"
    assert rec.resolver_version == RESOLVER_VERSION
    assert rec.resolved_at == now

    refused = record_from_outcome("s2", outcome_refuse("different length"), now=now)
    assert refused is not None
    assert refused.decision == "refuse" and refused.reason == "different length"
    assert refused.tidal_id is None and refused.score is None

    assert record_from_outcome("s3", ResolveOutcome("already_in_library"), now=now) is None


async def test_upsert_store_preserves_skip_flag_and_current_ids_track_version_and_age(
    db: Database,
) -> None:
    now = datetime(2026, 12, 23, 10, tzinfo=UTC)
    rec = ResolveRecord(
        source_id="s1",
        decision="match",
        method="exact",
        score=100.0,
        tidal_id="111",
        tidal_title="Song",
        tidal_artist="Artist",
        tidal_duration_s=200,
        resolved_at=now,
    )
    await upsert_record(db, rec)
    await upsert_record(
        db,
        ResolveRecord(
            source_id="s1",
            decision="match",
            method="isrc",
            score=100.0,
            tidal_id="222",
            resolved_at=now + timedelta(hours=1),
        ),
    )
    async with db.session() as s:
        row = await s.get(ResolveResult, "s1")
        assert row is not None
        row.ignored = True
    # A newer resolution replaces the decision but keeps the person's skip flag.
    await upsert_record(
        db,
        ResolveRecord(
            source_id="s1",
            decision="refuse",
            reason="different length",
            resolved_at=now + timedelta(hours=2),
        ),
    )
    rows = await resolve_rows(db)
    assert rows["s1"].decision == "refuse" and rows["s1"].reason == "different length"
    assert rows["s1"].tidal_id is None
    assert rows["s1"].ignored is True

    # Current = same resolver version and fresh enough.
    assert await current_ids(db, now=now + timedelta(hours=2)) == {"s1"}
    assert await current_ids(db, now=now + timedelta(hours=2), max_age_days=0) == set()
    assert (
        await current_ids(db, now=now + timedelta(hours=2), version=RESOLVER_VERSION + 1) == set()
    )

    await upsert_record(db, ResolveRecord(source_id="s2", decision="refuse", resolved_at=now))
    async with db.session() as s:
        row = await s.get(ResolveResult, "s2")
        assert row is not None
        row.resolver_version = RESOLVER_VERSION - 1
    assert await current_ids(db, now=now + timedelta(hours=2)) == {"s1"}


async def test_missing_queueable_selects_the_bulk_script_set(db: Database) -> None:
    await add_track(db, "a")
    await add_track(db, "b", url=None)
    await add_track(db, "c", target_id="nd1")
    await add_track(db, "d", ignored=True)
    await add_track(db, "e", playlist="p2", enabled=False)
    await add_track(db, "f", playlist="p3", present=False)
    ids = [t.source_id for t in await missing_queueable(db)]
    assert ids == ["a"]
    only = await missing_queueable(db, track_ids=["c", "a"])
    assert [t.source_id for t in only] == ["a"]


class StubTidal:
    def __init__(self, outcomes: dict[str, ResolveOutcome | Exception]) -> None:
        self.outcomes = outcomes
        self.calls: list[str] = []

    async def resolve(self, track: Track) -> ResolveOutcome:
        self.calls.append(track.source_id)
        outcome = self.outcomes.get(track.source_id)
        if outcome is None:
            return outcome_refuse("No Tidal search results", "not_found")
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


async def test_runner_writes_store_and_skips_current_rows_on_re_run(db: Database) -> None:
    await add_track(db, "s1", title="Alpha")
    await add_track(db, "s2", title="Beta")
    tidal_track_1 = tidal_track("111", title="Tidal Alpha", duration_s=200)
    tidal = StubTidal({"s1": outcome_match(tidal_track_1)})
    runner = ResolveRunner(db, tidal, gap_seconds=0)  # type: ignore[arg-type]
    assert runner.start() is True
    assert runner.start() is False  # one run at a time
    await runner.wait()
    status = runner.status()
    assert status.running is False
    assert status.total == 2 and status.done == 2 and status.errors == 0
    assert status.last_error == ""
    rows = await resolve_rows(db)
    assert rows["s1"].decision == "match" and rows["s1"].tidal_id == "111"
    assert rows["s2"].decision == "refuse" and rows["s2"].reason == "No Tidal search results"
    assert rows["s1"].resolver_version == RESOLVER_VERSION

    # A second run only touches tracks that are not current.
    tidal2 = StubTidal({"s1": outcome_match(tidal_track_1)})
    runner2 = ResolveRunner(db, tidal2, gap_seconds=0)  # type: ignore[arg-type]
    assert runner2.start() is True
    await runner2.wait()
    assert tidal2.calls == []
    assert runner2.status().total == 0

    # New missing tracks appear later: only those get resolved.
    await add_track(db, "s3", title="Gamma")
    tidal3 = StubTidal({})
    runner3 = ResolveRunner(db, tidal3, gap_seconds=0)  # type: ignore[arg-type]
    assert runner3.start() is True
    await runner3.wait()
    assert tidal3.calls == ["s3"]

    # --force re-resolves everything selected.
    tidal4 = StubTidal({"s1": outcome_match(tidal_track_1)})
    runner4 = ResolveRunner(db, tidal4, gap_seconds=0)  # type: ignore[arg-type]
    assert runner4.start(force=True) is True
    await runner4.wait()
    assert sorted(tidal4.calls) == ["s1", "s2", "s3"]

    # Explicit track ids limit the run to that selection.
    tidal5 = StubTidal({"s2": outcome_match(tidal_track_1)})
    runner5 = ResolveRunner(db, tidal5, gap_seconds=0)  # type: ignore[arg-type]
    assert runner5.start(track_ids=["s2"], force=True) is True
    await runner5.wait()
    assert tidal5.calls == ["s2"]
    assert (await resolve_rows(db))["s2"].decision == "match"


async def test_runner_stops_cleanly_on_auth_and_rate_limit_and_after_3_errors(
    db: Database,
) -> None:
    await add_track(db, "s1", title="Alpha")
    await add_track(db, "s2", title="Beta")
    auth = ResolveRunner(
        db,
        StubTidal({"s1": TidalUnauthorized("session expired")}),
        gap_seconds=0,  # type: ignore[arg-type]
    )
    assert auth.start() is True
    await auth.wait()
    st = auth.status()
    assert st.running is False and st.done == 0
    assert "authorization" in st.last_error.lower()
    assert await resolve_rows(db) == {}

    limited = ResolveRunner(
        db,
        StubTidal({"s1": TidalRateLimited("429")}),
        gap_seconds=0,  # type: ignore[arg-type]
    )
    limited.start()
    await limited.wait()
    assert "rate limit" in limited.status().last_error.lower()

    flaky = StubTidal(
        {
            "s1": TidalError("boom"),
            "s2": TidalError("boom"),
        }
    )
    await add_track(db, "s3", title="Gamma")
    flaky.outcomes["s3"] = TidalError("boom")
    errors = ResolveRunner(db, flaky, gap_seconds=0)  # type: ignore[arg-type]
    errors.start()
    await errors.wait()
    est = errors.status()
    assert est.done == 0 and est.errors == 3
    assert "3 Tidal errors" in est.last_error
    assert flaky.calls == ["s1", "s2", "s3"]
    assert await resolve_rows(db) == {}


async def test_queue_matches_runs_normal_guards_and_queues_each_tidal_id_once(
    db: Database, tmp_path: Path
) -> None:
    now = datetime(2026, 12, 23, 10, tzinfo=UTC)
    await add_track(db, "m1", title="Alpha")
    await add_track(db, "m2", title="Beta")
    await add_track(db, "m3", title="Gamma")  # shares Tidal id with m1
    await add_track(db, "m4", title="Already here", target_id="nd1")
    await add_track(db, "m5", title="Refused")
    await add_track(db, "m6", title="Queued already")
    await add_track(db, "m7", title="Skipped")
    for source_id, tidal_id in (("m1", "111"), ("m2", "222"), ("m3", "111"), ("m4", "444")):
        await upsert_record(
            db,
            ResolveRecord(
                source_id=source_id,
                decision="match",
                method="isrc",
                score=100.0,
                tidal_id=tidal_id,
                tidal_title=f"Tidal {tidal_id}",
                tidal_artist="Fake Artist",
                tidal_duration_s=200,
                resolved_at=now,
            ),
        )
    await upsert_record(
        db,
        ResolveRecord(
            source_id="m5", decision="refuse", reason="different length", resolved_at=now
        ),
    )
    await upsert_record(
        db,
        ResolveRecord(
            source_id="m6", decision="match", method="exact", tidal_id="666", resolved_at=now
        ),
    )
    await upsert_record(
        db,
        ResolveRecord(
            source_id="m7", decision="match", method="exact", tidal_id="777", resolved_at=now
        ),
    )
    async with db.session() as s:
        row = await s.get(ResolveResult, "m7")
        assert row is not None
        row.ignored = True
        s.add(
            Download(
                source_id="m6",
                source="tidal",
                url="https://open.spotify.com/track/x",
                title="Queued already",
                artists=["Fake Artist"],
                quality="high",
                status="queued",
            )
        )

    settings = make_settings(tmp_path)
    dl = Downloader(db, settings)
    all_ids = ["m1", "m2", "m3", "m4", "m5", "m6", "m7"]

    result = await queue_matches(db, dl, all_ids)
    assert result.queued == 2
    assert result.skipped_same_tidal == 1
    assert result.skipped_in_library == 1
    assert result.skipped_already_queued == 1
    assert result.skipped_ignored == 1
    assert result.skipped_not_match == 1
    assert result.skipped_other == 0
    async with db.session() as s:
        jobs = (await s.scalars(select(Download))).all()
    queued = sorted(j.source_id for j in jobs if j.status == "queued")
    assert queued == ["m1", "m2", "m6"]

    # Another track matching the same Tidal id is refused even before the first
    # queued job has started (queued rows have no provider_id yet).
    only_dupe = await queue_matches(db, dl, ["m3"])
    assert only_dupe.queued == 0
    assert only_dupe.skipped_same_tidal == 1

    # Second call queues nothing: the normal path sees the active jobs.
    again = await queue_matches(db, dl, all_ids)
    assert again.queued == 0
    assert again.skipped_already_queued == 3

    # No track ids means every match row in the store (same guards).
    every = await queue_matches(db, dl)
    assert every.queued == 0 and every.skipped_already_queued == 3


async def test_downloader_pause_and_resume(db: Database, tmp_path: Path) -> None:
    dl = Downloader(db, make_settings(tmp_path))
    assert await dl.paused_until("tidal") is None
    until = await dl.pause("tidal", 30)
    assert until > datetime.now(UTC)
    assert await dl.paused_until("tidal") == until
    assert await dl.paused_until("spotify") is None
    # Pausing again with a shorter time never shortens the current pause.
    later = await dl.pause("tidal", 5)
    assert later == until
    await dl.resume("tidal")
    assert await dl.paused_until("tidal") is None
