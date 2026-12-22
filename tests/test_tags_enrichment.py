"""Enrichment writes the library's tag conventions without blanking existing tags."""

from __future__ import annotations

import shutil
from pathlib import Path

import mutagen
import pytest

from metaphora.acquire.inbox import InboxImporter
from metaphora.acquire.tags import read_tags, write_full_tags
from metaphora.db.engine import Database
from metaphora.db.tables import Track

FIXTURE = Path(__file__).parent / "fixtures" / "silence.flac"


def copy_fixture(tmp_path: Path) -> Path:
    path = tmp_path / "x.flac"
    shutil.copy(FIXTURE, path)
    return path


def easy_tags(path: Path) -> dict[str, list[str]]:
    f = mutagen.File(path, easy=True)
    assert f is not None
    return {k.lower(): [str(v) for v in vals] for k, vals in f.tags.items()}


def test_write_full_tags_sets_tracknumber_discnumber_date_albumartist(tmp_path: Path) -> None:
    path = copy_fixture(tmp_path)
    assert write_full_tags(
        path,
        {
            "albumartist": "Band",
            "tracknumber": "6/13",
            "discnumber": "1/1",
            "date": "2019-03-01",
        },
    )
    tags = easy_tags(path)
    assert tags["albumartist"] == ["Band"]
    assert tags["tracknumber"] == ["6/13"]
    assert tags["discnumber"] == ["1/1"]
    assert tags["date"] == ["2019-03-01"]


def test_write_full_tags_does_not_blank_existing_tags(tmp_path: Path) -> None:
    path = copy_fixture(tmp_path)
    assert write_full_tags(path, {"tracknumber": "7", "date": "1999"})
    assert write_full_tags(path, {"tracknumber": "", "date": "", "albumartist": "Band"})
    tags = easy_tags(path)
    assert tags["tracknumber"] == ["7"]
    assert tags["date"] == ["1999"]
    assert tags["albumartist"] == ["Band"]


async def test_inbox_enrichment_fills_missing_tags(db: Database, tmp_path: Path) -> None:
    inbox, library = tmp_path / "inbox", tmp_path / "library"
    (inbox / "drop").mkdir(parents=True)
    path = inbox / "drop" / "song.flac"
    shutil.copy(FIXTURE, path)
    assert write_full_tags(path, {"title": "One", "artist": "Band", "album": "Album"})
    async with db.session() as s:
        s.add(
            Track(
                source_id="sp1",
                title="One",
                artists=["Band"],
                album="Album",
                isrc="GBX123",
                album_artist="Band",
                album_date="2019-03-01",
                album_total=13,
                track_number=6,
                disc_number=1,
            )
        )
    imp = InboxImporter(db, inbox, library, settle_seconds=0)
    for _ in range(3):
        await imp.sweep()
    dest = library / "Band" / "Album (2019)" / "06 One.flac"
    assert dest.exists()
    tags = read_tags(dest)
    assert tags and tags.year == "2019" and tags.track == 6
    raw = easy_tags(dest)
    assert raw["tracknumber"] == ["6/13"]
    assert raw["discnumber"] == ["1/1"]
    assert raw["date"] == ["2019-03-01"]
    assert raw["albumartist"] == ["Band"]
    assert raw["isrc"] == ["GBX123"]


async def test_inbox_enrichment_keeps_existing_tags_when_source_lacks_them(
    db: Database, tmp_path: Path
) -> None:
    inbox, library = tmp_path / "inbox", tmp_path / "library"
    (inbox / "drop").mkdir(parents=True)
    path = inbox / "drop" / "song.flac"
    shutil.copy(FIXTURE, path)
    assert write_full_tags(
        path,
        {
            "title": "One",
            "artist": "Band",
            "album": "Album",
            "tracknumber": "7/9",
            "date": "1999-01-01",
        },
    )
    async with db.session() as s:
        s.add(
            Track(
                source_id="sp1",
                title="One",
                artists=["Band"],
                album="Album",
                isrc="GBX123",
            )
        )
    imp = InboxImporter(db, inbox, library, settle_seconds=0)
    for _ in range(3):
        await imp.sweep()
    dest = library / "Band" / "Album (1999)" / "07 One.flac"
    assert dest.exists()
    raw = easy_tags(dest)
    assert raw["tracknumber"] == ["7/9"]
    assert raw["date"] == ["1999-01-01"]


@pytest.mark.parametrize(
    ("disc", "album_total", "expected_track", "expected_disc"),
    [
        (1, 13, "6/13", "1/1"),
        (2, None, "6", "2"),
    ],
)
def test_enrichment_meta_number_formats(
    disc: int, album_total: int | None, expected_track: str, expected_disc: str
) -> None:
    from metaphora.acquire.inbox import _enrichment_meta

    row = Track(
        source_id="sp1",
        title="One",
        artists=["Band"],
        album="Album",
        album_artist="",
        album_date="2019",
        album_total=album_total,
        track_number=6,
        disc_number=disc,
    )
    meta = _enrichment_meta(row)
    assert meta["albumartist"] == "Band"  # falls back to primary artist
    assert meta["tracknumber"] == expected_track
    assert meta["discnumber"] == expected_disc
    assert meta["date"] == "2019"


def test_enrichment_meta_omits_missing_values() -> None:
    from metaphora.acquire.inbox import _enrichment_meta

    row = Track(source_id="sp1", title="One", artists=["Band"], album="Album")
    meta = _enrichment_meta(row)
    assert "tracknumber" not in meta
    assert "discnumber" not in meta
    assert "date" not in meta
    assert "isrc" not in meta
