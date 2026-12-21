"""Layout template, folder reuse, multi-disc, tag writing and library dedup."""

from __future__ import annotations

import shutil
from dataclasses import replace
from pathlib import Path

import mutagen

from metaphora.acquire.inbox import InboxImporter, destination
from metaphora.acquire.tags import FileTags, write_full_tags
from metaphora.db.engine import Database
from metaphora.db.tables import Track

FIXTURE = Path(__file__).parent / "fixtures" / "silence.flac"

TAGS = FileTags(
    title="Beware of Dogs",
    artist="Florence + The Machine",
    album_artist="Florence + The Machine",
    album="Beware of the Dogs",
    track=3,
    disc=1,
    year="2019",
    isrc="GBUM71805321",
)

F = "Florence + The Machine"


def test_default_layout_matches_old_behaviour(tmp_path: Path) -> None:
    dest = destination(tmp_path, "", TAGS, ".flac")
    assert dest == tmp_path / F / "Beware of the Dogs (2019)" / "03 Beware of Dogs.flac"


def test_preset_layout_year_in_tags_only(tmp_path: Path) -> None:
    dest = destination(tmp_path, "", TAGS, ".flac", layout="{artist}/{album}/{title}{ext}")
    assert dest == tmp_path / F / "Beware of the Dogs" / "Beware of Dogs.flac"


def test_album_folder_reused_case_insensitively(tmp_path: Path) -> None:
    existing = tmp_path / F.casefold() / "BEWARE OF  THE   DOGS"
    existing.mkdir(parents=True)
    dest = destination(tmp_path, "", TAGS, ".flac", layout="{artist}/{album}/{title}{ext}")
    assert dest.parent == existing


def test_multidisc_subfolder(tmp_path: Path) -> None:
    tags = replace(TAGS, disc=2)
    dest = destination(tmp_path, "", tags, ".flac", multidisc="subfolder")
    assert dest.parent.name == "CD2"
    flat = destination(tmp_path, "", tags, ".flac", multidisc="flat")
    assert flat.name == "2-03 Beware of Dogs.flac"


def test_write_full_tags_keeps_existing(tmp_path: Path) -> None:
    path = tmp_path / "x.flac"
    shutil.copy(FIXTURE, path)
    f = mutagen.File(path, easy=True)
    assert f is not None
    f["tracknumber"] = ["7"]
    f["date"] = ["2019"]
    f.save()
    assert write_full_tags(path, {"title": "T", "isrc": "ABC"})
    f = mutagen.File(path, easy=True)
    assert f["title"] == ["T"]
    assert f["tracknumber"] == ["7"]  # kept
    assert f["date"] == ["2019"]  # kept


def test_trackpad_placeholder() -> None:
    dest = destination(
        Path("/lib"), "", TAGS, ".flac", layout="{artist}/{album}/{trackpad}{title}{ext}"
    )
    assert dest.name == "03 Beware of Dogs.flac"


async def test_enriched_tags_feed_destination_layout(db: Database, tmp_path: Path) -> None:
    inbox, library = tmp_path / "inbox", tmp_path / "library"
    inbox.mkdir()
    library.mkdir()
    src = inbox / "new.flac"
    shutil.copy(FIXTURE, src)
    assert write_full_tags(src, {"title": "One", "artist": "Band", "album": "Album"})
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
                album_total=10,
                track_number=3,
                disc_number=1,
            )
        )
    imp = InboxImporter(
        db,
        inbox,
        library,
        settle_seconds=0,
        layout="{artist}/{album}/{track}-{title}{ext}",
    )
    for _ in range(3):
        await imp.sweep()
    assert (library / "Band" / "Album" / "03-One.flac").exists()
