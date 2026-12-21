"""Reading and writing the few tags the importer cares about."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

import mutagen

log = logging.getLogger(__name__)

AUDIO_EXTENSIONS = frozenset(
    {
        ".flac",
        ".mp3",
        ".m4a",
        ".alac",
        ".aac",
        ".ogg",
        ".oga",
        ".opus",
        ".wav",
        ".aiff",
        ".aif",
        ".wv",
        ".ape",
        ".dsf",
    }
)


@dataclass(frozen=True, slots=True)
class FileTags:
    title: str
    artist: str
    album_artist: str
    album: str
    track: int | None = None
    disc: int | None = None
    year: str | None = None
    isrc: str | None = None

    @property
    def folder_artist(self) -> str:
        return self.album_artist or self.artist

    @property
    def complete(self) -> bool:
        return bool(self.title and self.folder_artist and self.album)


def _first(tags: dict[str, list[str]], *keys: str) -> str:
    for k in keys:
        v = tags.get(k)
        if v and str(v[0]).strip():
            return str(v[0]).strip()
    return ""


def _num(value: str) -> int | None:
    head = value.split("/")[0].strip()
    return int(head) if head.isdigit() else None


def read_tags(path: Path) -> FileTags | None:
    try:
        f = mutagen.File(path, easy=True)
    except Exception as exc:
        log.warning("Cannot read tags from %s: %s", path.name, exc)
        return None
    if f is None or f.tags is None:
        return None
    t = {k.lower(): [str(x) for x in v] for k, v in f.tags.items()}
    date = _first(t, "date", "originaldate", "year")
    return FileTags(
        title=_first(t, "title"),
        artist=_first(t, "artist"),
        album_artist=_first(t, "albumartist", "album artist"),
        album=_first(t, "album"),
        track=_num(_first(t, "tracknumber")),
        disc=_num(_first(t, "discnumber")),
        year=date[:4] if date[:4].isdigit() else None,
        isrc=_first(t, "isrc") or None,
    )


def write_isrc(path: Path, isrc: str) -> bool:
    """Add an ISRC tag so future matching is exact. Returns False if the format can't take it."""
    try:
        f = mutagen.File(path, easy=True)
        if f is None:
            return False
        if f.tags is None:
            f.add_tags()
        f["isrc"] = [isrc]
        f.save()
        return True
    except Exception as exc:
        log.info("Could not write ISRC to %s: %s", path.name, exc)
        return False


def write_full_tags(path: Path, meta: dict[str, str]) -> bool:
    """Write source metadata onto a file, keeping any tags the file already has.

    Keys are easy-tag names: title, artist, albumartist, album, tracknumber,
    discnumber, date, isrc. Returns False if the format can't take tags.
    """
    try:
        f = mutagen.File(path, easy=True)
        if f is None:
            return False
        if f.tags is None:
            f.add_tags()
        for key, value in meta.items():
            if value:
                f[key] = [value]
        f.save()
        return True
    except Exception as exc:
        log.info("Could not write tags to %s: %s", path.name, exc)
        return False
