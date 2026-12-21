"""Build a small sample music library that partly matches the demo playlists.

    python scripts/dev_library.py ./devdata/music

Needs ffmpeg. Files are silent FLACs with real tags and realistic lengths.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from mutagen.flac import FLAC

from metaphora.sources.demo.data import PLAYLISTS

VARIANTS = {
    "Glass Motorway - 2019 Remaster": "Glass Motorway (Remastered)",
    "Sourdough": "Sour Dough",
    "Cold Engine": "Cold Engine (Saltwork Version)",
}
EXTRA = [
    ("Breakwater", "The Low Tides", "Saltwork", 210),
    ("Night Freight", "Harbour Static", "Night Freight", 276),
    ("Small Hours", "Wren & Fable", "Small Hours", 201),
]


def make(
    root: Path, title: str, artist: str, album: str, secs: int, isrc: str | None, n: int
) -> None:
    folder = root / artist.split(" feat. ")[0] / album
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{n:02d} {title}.flac".replace("/", "_")
    if path.exists():
        return
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=8000:cl=mono",
            "-t",
            str(secs),
            "-y",
            str(path),
        ],
        check=True,
    )
    f = FLAC(path)
    f["title"], f["artist"], f["album"] = title, artist, album
    f["albumartist"] = artist.split(" feat. ")[0]
    f["tracknumber"] = str(n)
    if isrc:
        f["isrc"] = isrc
    f.save()


def main(root: Path) -> None:
    n = 0
    seen: set[tuple[str, str]] = set()
    for p in PLAYLISTS:
        for title, artist, album, secs, isrc, mode in p["tracks"]:  # type: ignore[attr-defined]
            if mode is None or (title, artist) in seen:
                continue
            seen.add((title, artist))
            n += 1
            make(
                root,
                VARIANTS.get(title, title) if mode != "same" else title,
                artist,
                album,
                secs + (1 if mode == "variant" else 0),
                isrc,
                n,
            )
    for title, artist, album, secs in EXTRA:
        n += 1
        make(root, title, artist, album, secs, None, n)
    print(f"Library ready in {root}")


if __name__ == "__main__":
    main(Path(sys.argv[1] if len(sys.argv) > 1 else "devdata/music"))
