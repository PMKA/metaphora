"""The import inbox.

Drop purchased or ripped files into the inbox folder. Metaphora waits until a
file has stopped changing, reads its tags, and moves it into the library as
``Album Artist/Album (Year)/NN Title.ext``. Every move is atomic: the file is
first copied to a temporary name inside the destination folder (so on the same
share) and then renamed into place, so Navidrome never sees half a file. Existing
files are never overwritten.

The inbox is polled rather than watched, because file-change notifications don't
cross SMB or NFS mounts.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import shutil
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select

from metaphora.acquire.tags import AUDIO_EXTENSIONS, FileTags, read_tags, write_isrc
from metaphora.core.matching import artist_keys, clean_title
from metaphora.db.engine import Database
from metaphora.db.tables import Import, Track

log = logging.getLogger(__name__)

NEEDS_TAGS = "_needs_tags"
DUPLICATES = "_duplicates"
COVER_NAMES = ("cover.jpg", "cover.png", "folder.jpg", "folder.png", "front.jpg", "front.png")
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(text: str, limit: int = 120) -> str:
    cleaned = _UNSAFE.sub("_", text).strip().strip(".")
    return (cleaned or "Unknown")[:limit].rstrip()


def destination(library: Path, subdir: str, tags: FileTags, ext: str) -> Path:
    album = tags.album + (f" ({tags.year})" if tags.year else "")
    number = ""
    if tags.track is not None:
        number = f"{tags.track:02d} "
        if tags.disc and tags.disc > 1:
            number = f"{tags.disc}-{number}"
    base = library / subdir if subdir else library
    return (
        base
        / safe_name(tags.folder_artist)
        / safe_name(album)
        / f"{number}{safe_name(tags.title)}{ext.lower()}"
    )


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def atomic_copy(src: Path, dest: Path) -> None:
    """Copy src to dest via a temp file in dest's folder, then rename. Never overwrites."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".metaphora-{uuid.uuid4().hex}{dest.suffix}.part"
    try:
        with src.open("rb") as fin, tmp.open("wb") as fout:
            shutil.copyfileobj(fin, fout, 1 << 20)
            fout.flush()
            os.fsync(fout.fileno())
        if dest.exists():
            raise FileExistsError(dest)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


@dataclass(slots=True)
class _Seen:
    size: int
    mtime: float
    stable_rounds: int = 0


@dataclass(frozen=True, slots=True)
class ImportOutcome:
    status: str  # imported | duplicate | needs_tags | failed
    dest: Path | None = None
    message: str = ""


class InboxImporter:
    def __init__(
        self,
        db: Database,
        inbox: Path,
        library: Path,
        *,
        subdir: str = "",
        settle_seconds: float = 20.0,
        delete_duplicates: bool = False,
        after_import: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        self.db = db
        self.inbox = inbox
        self.library = library
        self.subdir = subdir
        self.settle = settle_seconds
        self.delete_duplicates = delete_duplicates
        self.after_import = after_import
        self._seen: dict[Path, _Seen] = {}
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        log.info("Watching %s for new music (library: %s)", self.inbox, self.library)
        while not self._stop.is_set():
            try:
                await self.sweep()
            except Exception:
                log.exception("Inbox sweep failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=max(self.settle / 2, 2))

    def _ready_files(self) -> list[Path]:
        """Files whose size and mtime haven't changed for two sweeps."""
        ready: list[Path] = []
        current: set[Path] = set()
        for root, dirs, files in os.walk(self.inbox):
            dirs[:] = [d for d in dirs if not d.startswith((".", NEEDS_TAGS, DUPLICATES))]
            for name in files:
                p = Path(root) / name
                if name.startswith(".") or p.suffix.lower() not in AUDIO_EXTENSIONS:
                    continue
                try:
                    st = p.stat()
                except FileNotFoundError:
                    continue
                current.add(p)
                prev = self._seen.get(p)
                if prev and prev.size == st.st_size and prev.mtime == st.st_mtime:
                    prev.stable_rounds += 1
                    if prev.stable_rounds >= 2:
                        ready.append(p)
                else:
                    self._seen[p] = _Seen(st.st_size, st.st_mtime)
        for gone in set(self._seen) - current:
            del self._seen[gone]
        return sorted(ready)

    async def sweep(self) -> int:
        imported = 0
        for path in self._ready_files():
            self._seen.pop(path, None)
            tags = await asyncio.to_thread(read_tags, path)
            if tags and tags.complete and not tags.isrc:
                # Tag before the move, so the library only ever sees the finished file.
                isrc = await self._isrc_for(tags)
                if isrc:
                    tagged: bool = await asyncio.to_thread(write_isrc, path, isrc)
                    if tagged:
                        log.info("Tagged %s with ISRC %s", path.name, isrc)
            outcome = await asyncio.to_thread(self.import_file, path, tags)
            await self._record(path, tags, outcome)
            if outcome.status == "imported":
                imported += 1
                await asyncio.to_thread(self._carry_cover, path.parent, outcome.dest)
        if imported:
            await asyncio.to_thread(self._tidy)
            if self.after_import:
                await self.after_import(imported)
        return imported

    def import_file(self, path: Path, tags: FileTags | None = None) -> ImportOutcome:
        tags = tags or read_tags(path)
        if tags is None or not tags.complete:
            moved = self._park(path, NEEDS_TAGS)
            return ImportOutcome(
                "needs_tags", None, f"Missing title, artist or album tags; moved to {moved}"
            )
        dest = destination(self.library, self.subdir, tags, path.suffix)
        if dest.exists():
            if _sha256(dest) == _sha256(path):
                if self.delete_duplicates:
                    path.unlink()
                    return ImportOutcome("duplicate", dest, "Already in the library; removed")
                self._park(path, DUPLICATES)
                return ImportOutcome("duplicate", dest, "Already in the library")
            stem, n = dest.stem, 2
            while dest.exists():
                dest = dest.with_name(f"{stem} ({n}){dest.suffix}")
                n += 1
        try:
            atomic_copy(path, dest)
            path.unlink()
        except Exception as exc:
            return ImportOutcome("failed", None, f"{exc.__class__.__name__}: {exc}")
        return ImportOutcome("imported", dest)

    def _park(self, path: Path, folder: str) -> str:
        target = self.inbox / folder / path.relative_to(self.inbox)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target = target.with_name(f"{target.stem}-{uuid.uuid4().hex[:6]}{target.suffix}")
        shutil.move(str(path), target)
        return str(target.relative_to(self.inbox))

    def _carry_cover(self, src_dir: Path, dest: Path | None) -> None:
        if dest is None:
            return
        for name in COVER_NAMES:
            src = src_dir / name
            if src.exists() and not (dest.parent / name).exists():
                try:
                    atomic_copy(src, dest.parent / name)
                except OSError as exc:
                    log.warning("Could not copy %s: %s", src, exc)
                break

    def _tidy(self) -> None:
        """Remove inbox folders left holding nothing but cover art after an import."""
        for root, _dirs, _files in os.walk(self.inbox, topdown=False):
            p = Path(root)
            if p == self.inbox or {NEEDS_TAGS, DUPLICATES} & set(p.relative_to(self.inbox).parts):
                continue
            children = list(p.iterdir())
            if any(c.is_dir() for c in children):
                continue
            if all(c.name.lower() in COVER_NAMES for c in children):
                for c in children:
                    c.unlink()
                p.rmdir()

    async def _record(self, path: Path, tags: FileTags | None, outcome: ImportOutcome) -> None:
        async with self.db.session() as s:
            s.add(
                Import(
                    file_name=path.name,
                    dest_path=str(outcome.dest) if outcome.dest else None,
                    artist=tags.folder_artist if tags else "",
                    album=tags.album if tags else "",
                    title=tags.title if tags else "",
                    status=outcome.status,
                    message=outcome.message,
                )
            )
        log.info("Import %s: %s %s", outcome.status, path.name, outcome.message)

    async def _isrc_for(self, tags: FileTags) -> str | None:
        """If the file is clearly one of the missing tracks, return that track's ISRC."""
        title = clean_title(tags.title)
        keys = artist_keys([tags.artist, tags.album_artist])
        async with self.db.session() as s:
            rows = (
                await s.scalars(
                    select(Track).where(Track.target_id.is_(None), Track.isrc.is_not(None))
                )
            ).all()
        hits = {
            r.isrc for r in rows if clean_title(r.title) == title and artist_keys(r.artists) & keys
        }
        return hits.pop() if len(hits) == 1 else None
