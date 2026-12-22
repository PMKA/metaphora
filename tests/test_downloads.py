from __future__ import annotations

import asyncio
import stat
from pathlib import Path

from metaphora.acquire.download import Downloader
from metaphora.config import Settings
from metaphora.db.engine import Database
from metaphora.db.tables import Download, Track

FAKE_BIN = """#!/bin/sh
out=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    *) shift ;;
  esac
done
mkdir -p "$out"
echo fake > "$out/Fake Artist - Fake Song.flac"
"""


def make_settings(tmp_path: Path) -> Settings:
    bin_path = tmp_path / "fake-spotify-lossless"
    bin_path.write_text(FAKE_BIN)
    bin_path.chmod(bin_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return Settings(
        data_dir=tmp_path,
        inbox_dir=tmp_path / "inbox",
        library_dir=tmp_path / "library",
        download_bin=bin_path,
        download_gap_seconds=0,
    )


async def wait_for(db: Database, source_id: str, status: str, timeout: float = 10.0) -> Download:  # noqa: ASYNC109
    async def poll() -> Download:
        async with db.session() as s:
            row = await s.get(Download, (source_id, "spotify"))
            assert row is not None
            if row.status != status:
                raise RuntimeError(f"status {row.status}")
            return row

    for _ in range(int(timeout * 10)):
        try:
            return await poll()
        except RuntimeError:
            await asyncio.sleep(0.1)
    raise AssertionError(f"job never reached {status}")


async def test_download_runs_and_files_into_inbox(db: Database, tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    async with db.session() as s:
        s.add(
            Track(
                source_id="t1",
                title="Fake Song",
                artists=["Fake Artist"],
                url="https://open.spotify.com/track/t1",
            )
        )
    dl = Downloader(db, settings)
    queued = await dl.enqueue(["t1"], quality="flac")
    assert queued == 1
    await dl.start()
    job = await wait_for(db, "t1", "done")
    assert job.file_name == "Fake Artist - Fake Song.flac"
    assert (settings.inbox_dir / job.file_name).exists()
    await dl.stop()


async def test_enqueue_is_idempotent(db: Database, tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    async with db.session() as s:
        s.add(
            Track(
                source_id="t1",
                title="Fake Song",
                artists=["Fake Artist"],
                url="https://open.spotify.com/track/t1",
            )
        )
    dl = Downloader(db, settings)
    assert await dl.enqueue(["t1"]) == 1
    assert await dl.enqueue(["t1"]) == 0  # already queued


async def test_quality_selector_restricts_and_persists(db: Database, tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    dl = Downloader(db, settings)
    assert await dl.current_quality() == "flac"  # default
    await dl.set_quality("ogg320")
    assert await dl.current_quality() == "ogg320"
    async with db.session() as s:
        s.add(Track(source_id="t1", title="Fake Song", artists=["Fake Artist"], url="u"))
    await dl.enqueue(["t1"])
    async with db.session() as s:
        row = await s.get(Download, ("t1", "spotify"))
    assert row is not None and row.quality == "ogg320"


async def test_proxy_env_is_passed_to_binary(db: Database, tmp_path: Path) -> None:
    script = tmp_path / "env-bin"
    script.write_text(
        "#!/bin/sh\n"
        'env | grep ^HTTPS_PROXY= > "$PROXY_OUT"\n'
        'o=""; while [ $# -gt 0 ]; do case "$1" in -o) o=$2; shift 2;; *) shift;; esac; done\n'
        'mkdir -p "$o"\n'
        'echo fake > "$o/Fake Artist - Fake Song.flac"\n'
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    settings = make_settings(tmp_path)
    settings.download_bin = script
    settings.download_proxy = "http://10.0.0.5:8888"
    proxy_out = tmp_path / "proxy.txt"
    settings.data_dir = tmp_path
    import os as _os

    _os.environ["PROXY_OUT"] = str(proxy_out)
    async with db.session() as s:
        s.add(Track(source_id="t1", title="Fake Song", artists=["Fake Artist"], url="u"))
    dl = Downloader(db, settings)
    await dl.enqueue(["t1"])
    await dl.start()
    await wait_for(db, "t1", "done")
    assert proxy_out.read_text().strip() == "HTTPS_PROXY=http://10.0.0.5:8888"
    await dl.stop()


async def test_failed_binary_marks_job_failed(db: Database, tmp_path: Path) -> None:
    bad = tmp_path / "bad-bin"
    bad.write_text("#!/bin/sh\necho 'no credentials' >&2\nexit 3\n")
    bad.chmod(bad.stat().st_mode | stat.S_IXUSR)
    settings = make_settings(tmp_path)
    settings.download_bin = bad
    async with db.session() as s:
        s.add(Track(source_id="t1", title="Fake Song", artists=["Fake Artist"], url="u"))
    dl = Downloader(db, settings)
    await dl.enqueue(["t1"])
    await dl.start()
    job = await wait_for(db, "t1", "failed")
    assert "no credentials" in job.error
    await dl.stop()


async def test_flac_only_track_is_marked_no_flac_and_not_requeued(
    db: Database, tmp_path: Path
) -> None:
    no_flac = tmp_path / "no-flac-bin"
    no_flac.write_text(
        "#!/bin/sh\necho 'this track does not offer the requested format (flac)' >&2\nexit 1\n"
    )
    no_flac.chmod(no_flac.stat().st_mode | stat.S_IXUSR)
    settings = make_settings(tmp_path)
    settings.download_bin = no_flac
    settings.download_quality = "flac"
    async with db.session() as s:
        s.add(
            Track(
                source_id="t1",
                title="Only OGG",
                artists=["Band"],
                url="https://open.spotify.com/track/t1",
            )
        )
    dl = Downloader(db, settings)
    assert await dl.enqueue(["t1"], quality="flac") == 1
    await dl.start()
    job = await wait_for(db, "t1", "no_flac")
    assert "FLAC" in job.error
    await dl.stop()
    assert await dl.enqueue_missing() == 0
    assert await dl.enqueue(["t1"], quality="flac") == 0
    # Choosing a lower quality explicitly can still retry it.
    assert await dl.enqueue(["t1"], quality="best") == 1


PROGRESS_BIN = """#!/bin/sh
out=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    *) shift ;;
  esac
done
mkdir -p "$out"
printf '0123456789' > "$out/Fake Artist - Fake Song.flac.part"
echo "Audio file 123 (FLAC_FLAC, 1000000 bit/s)"
sleep 2.2
mv "$out/Fake Artist - Fake Song.flac.part" "$out/Fake Artist - Fake Song.flac"
echo "Audio completed"
"""


async def test_progress_tracks_part_size_bitrate_and_estimate(db: Database, tmp_path: Path) -> None:
    script = tmp_path / "progress-bin"
    script.write_text(PROGRESS_BIN)
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    settings = make_settings(tmp_path)
    settings.download_bin = script
    async with db.session() as s:
        s.add(
            Track(
                source_id="t1",
                title="Fake Song",
                artists=["Fake Artist"],
                duration_ms=16_000,
                url="https://open.spotify.com/track/t1",
            )
        )
    dl = Downloader(db, settings)
    await dl.enqueue(["t1"], quality="flac")
    await dl.start()

    async def running() -> Download:
        async with db.session() as s:
            row = await s.get(Download, ("t1", "spotify"))
            assert row is not None
            return row

    saw_progress = False
    for _ in range(30):
        row = await running()
        if row.status == "running" and row.bytes_done and row.bitrate == 1_000_000:
            saw_progress = True
            assert row.bytes_total_est == 2_000_000  # 1 Mbps * 16 s / 8
            assert row.started_at is not None
            break
        await asyncio.sleep(0.1)
    assert saw_progress
    job = await wait_for(db, "t1", "done")
    assert job.file_name == "Fake Artist - Fake Song.flac"
    assert job.bytes_done == 10
    assert job.bytes_total_est == 2_000_000
    assert job.bitrate == 1_000_000
    await dl.stop()


CONCURRENT_BIN = """#!/bin/sh
out=""
url=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    *) url="$1"; shift ;;
  esac
done
mkdir -p "$out"
name="${url##*/}"
touch "$out/active-$name"
n=$(ls "$out"/active-* 2>/dev/null | wc -l | tr -d ' ')
if [ "$n" -gt "$(cat "$out/max" 2>/dev/null || echo 0)" ]; then echo "$n" > "$out/max"; fi
sleep 1
rm -f "$out/active-$name"
echo fake > "$out/Fake Artist - $name.flac"
"""


async def test_worker_pool_runs_configured_number_concurrently(
    db: Database, tmp_path: Path
) -> None:
    script = tmp_path / "concurrent-bin"
    script.write_text(CONCURRENT_BIN)
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    settings = make_settings(tmp_path)
    settings.download_bin = script
    async with db.session() as s:
        for name in ("t1", "t2"):
            s.add(
                Track(
                    source_id=name,
                    title=name,
                    artists=["Fake Artist"],
                    url=f"https://open.spotify.com/track/{name}",
                )
            )
    dl = Downloader(db, settings)
    await dl.set_workers(2)
    assert await dl.current_workers() == 2
    await dl.enqueue(["t1", "t2"], quality="flac")
    await dl.start()
    await wait_for(db, "t1", "done")
    await wait_for(db, "t2", "done")
    assert int((settings.inbox_dir / "max").read_text()) >= 2
    await dl.stop()


async def test_auto_download_respects_per_sync_cap(db: Database, tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    settings.download_bin = tmp_path / "unused"
    async with db.session() as s:
        for name in ("t1", "t2", "t3"):
            s.add(
                Track(
                    source_id=name,
                    title=name,
                    artists=["Band"],
                    url=f"https://open.spotify.com/track/{name}",
                )
            )
    dl = Downloader(db, settings)
    await dl.set_auto_limit(2)
    assert await dl.current_auto_limit() == 2
    assert await dl.enqueue_missing() == 2
    assert await dl.current_workers() == 1


def test_default_bin_path_in_non_editable_install(tmp_path: Path) -> None:
    from metaphora.acquire.download import BIN_NAME, default_bin_path

    packaged = Path("/app/.venv/lib/python3.13/site-packages/metaphora/acquire/download.py")
    assert default_bin_path(packaged, Path("/app/.venv")) == Path("/app/bin") / BIN_NAME

    checkout = Path("/tmp/repo/src/metaphora/acquire/download.py")
    assert default_bin_path(checkout, Path("/tmp/repo/.venv")) == Path("/tmp/repo/bin") / BIN_NAME

    # An existing packaged file wins over the checkout layout.
    bin_dir = tmp_path / "app" / "bin"
    bin_dir.mkdir(parents=True)
    binary = bin_dir / BIN_NAME
    binary.write_bytes(b"x")
    assert default_bin_path(packaged, tmp_path / "app" / ".venv") == binary


def test_rate_limit_error_detection() -> None:
    from metaphora.acquire.download import is_rate_limit_error

    assert is_rate_limit_error(
        "Spotify is rate limiting this account; wait and run the command again, "
        "completed files are kept"
    )
    assert not is_rate_limit_error("this track does not offer the requested format (flac)")


async def test_simultaneous_throttles_make_one_pause(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from metaphora.acquire.download import Downloader
    from metaphora.config import Settings
    from metaphora.db.engine import Database, migrate

    settings = Settings(data_dir=tmp_path, inbox_dir=tmp_path / "in", library_dir=tmp_path / "lib")
    await __import__("asyncio").to_thread(migrate, settings.db_path)
    db = Database(settings.db_path)
    try:
        dl = Downloader(db, settings)
        first = await dl._pause()
        assert await dl._pause() == first
        assert await dl._pause() == first
        assert await dl.paused_until() == first
    finally:
        await db.close()
