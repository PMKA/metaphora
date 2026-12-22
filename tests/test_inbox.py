import shutil
from pathlib import Path

from mutagen.flac import FLAC
from sqlalchemy import select

from metaphora.acquire.inbox import DUPLICATES, NEEDS_TAGS, InboxImporter, safe_name
from metaphora.acquire.tags import read_tags
from metaphora.db.engine import Database
from metaphora.db.tables import Import, Track

FIXTURE = Path(__file__).parent / "fixtures" / "silence.flac"


def make(path: Path, **tags: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURE, path)
    f = FLAC(path)
    for k, v in tags.items():
        f[k] = v
    f.save()
    return path


async def settle(imp: InboxImporter) -> int:
    total = 0
    for _ in range(3):
        total += await imp.sweep()
    return total


async def test_imports_tagged_file_atomically(db: Database, tmp_path: Path) -> None:
    inbox, library = tmp_path / "inbox", tmp_path / "library"
    library.mkdir()
    make(
        inbox / "Some Album" / "x.flac",
        title="Song: One",
        artist="Band",
        albumartist="Band",
        album="Album",
        tracknumber="3/10",
        discnumber="2",
        date="1999-01-01",
    )
    (inbox / "Some Album" / "cover.jpg").write_bytes(b"jpg")
    async with db.session() as s:
        s.add(Track(source_id="sp1", title="Song: One", artists=["Band"], isrc="GBX123"))
    calls: list[int] = []
    imported_ids: list[str] = []

    async def after(n: int, ids: list[str]) -> None:
        calls.append(n)
        imported_ids.extend(ids)

    imp = InboxImporter(db, inbox, library, settle_seconds=0, after_import=after)
    assert await settle(imp) == 1
    dest = library / "Band" / "Album (1999)" / "2-03 Song_ One.flac"
    assert dest.exists() and (dest.parent / "cover.jpg").exists()
    assert not (inbox / "Some Album").exists()
    assert not list(dest.parent.glob(".metaphora-*"))
    tags = read_tags(dest)
    assert tags and tags.isrc == "GBX123"
    assert calls == [1]
    assert imported_ids == ["sp1"]
    async with db.session() as s:
        rows = (await s.scalars(select(Import))).all()
        assert [r.status for r in rows] == ["imported"]


async def test_untagged_and_duplicates_are_parked(db: Database, tmp_path: Path) -> None:
    inbox, library = tmp_path / "inbox", tmp_path / "library"
    make(inbox / "bare.flac")
    src = make(inbox / "dup.flac", title="T", artist="A", album="Al")
    existing = library / "A" / "Al" / "T.flac"
    existing.parent.mkdir(parents=True)
    shutil.copy(src, existing)
    imp = InboxImporter(db, inbox, library, settle_seconds=0)
    assert await settle(imp) == 0
    assert (inbox / NEEDS_TAGS / "bare.flac").exists()
    assert (inbox / DUPLICATES / "dup.flac").exists()
    assert existing.exists()


async def test_never_overwrites_different_file(db: Database, tmp_path: Path) -> None:
    inbox, library = tmp_path / "inbox", tmp_path / "library"
    make(inbox / "new.flac", title="T", artist="A", album="Al", comment="new")
    existing = make(library / "A" / "Al" / "T.flac", title="T", artist="A", album="Al")
    before = existing.read_bytes()
    imp = InboxImporter(db, inbox, library, settle_seconds=0)
    assert await settle(imp) == 1
    assert existing.read_bytes() == before
    assert (library / "A" / "Al" / "T (2).flac").exists()


def test_safe_name() -> None:
    assert safe_name('AC/DC: "Live"') == "AC_DC_ _Live_"
    assert safe_name("...") == "Unknown"
