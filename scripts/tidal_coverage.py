#!/usr/bin/env python3
"""Resolve coverage-sample.csv rows on Tidal (resolve-only preview; no downloads).

Each row is resolved with the same rules Metaphora uses (ISRC first, then
title+artist search through core.matching.Matcher) using the tiddl session in
``$TIDDL_PATH/auth.json`` (the one-time ``tiddl auth login`` owns it). The CSV's
``on_tidal (y/n)`` column is filled and a ``<csv>.detail.json`` sidecar records
the chosen Tidal match (id, title, artist, album, duration, ISRC, method,
score) or the Matcher's refusal reason for every row.

The CSV has no track durations, so this script matches on title/artist (and
ISRC) without checking length. Metaphora's live resolve uses Spotify's real
duration and can refuse a row this script marked ``y`` (for example when the
Tidal and Spotify lengths differ by more than the tolerance), so the coverage
count is a ceiling, not the expected download yield.

    # login once in the container (operator):
    #   TIDDL_PATH=/data/tiddl tiddl auth login
    python scripts/tidal_coverage.py coverage-sample.csv --tiddl-path /data/tiddl --limit 50
    python scripts/tidal_coverage.py sample.csv --fixture tests/fixtures/tidal_sample.json
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

# Repo import: run from the repo root with `uv run python scripts/tidal_coverage.py ...`
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from metaphora.acquire.tidal import (  # noqa: E402
    ResolveOutcome,
    TidalApi,
    TidalAuth,
    TidalError,
    TidalResolver,
    TidalTrack,
)
from metaphora.core.matching import MatcherConfig  # noqa: E402
from metaphora.db.tables import Track  # noqa: E402

ON_TIDAL_COLUMN = "on_tidal (y/n)"
DETAIL_COLUMN = "_detail"


@dataclass
class Row:
    n: str
    artist: str
    title: str
    album: str
    year: str
    isrc: str
    raw: dict[str, str]

    def as_track(self) -> Track:
        return Track(
            source_id=self.n or self.title,
            url="",
            title=self.title,
            artists=[a.strip() for a in self.artist.split(",") if a.strip()],
            album=self.album,
            isrc=self.isrc or None,
        )


def read_rows(path: Path) -> list[Row]:
    with path.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames is None:
            raise SystemExit(f"{path}: empty CSV")
        if ON_TIDAL_COLUMN not in reader.fieldnames:
            raise SystemExit(f"{path}: no {ON_TIDAL_COLUMN!r} column (found {reader.fieldnames})")
        rows = []
        for raw in reader:
            rows.append(
                Row(
                    n=(raw.get("n") or "").strip(),
                    artist=(raw.get("artist") or "").strip(),
                    title=(raw.get("title") or "").strip(),
                    album=(raw.get("album") or "").strip(),
                    year=(raw.get("year") or "").strip(),
                    isrc=(raw.get("isrc") or "").strip(),
                    raw=raw,
                )
            )
        return rows


def write_rows(path: Path, rows: list[Row], details: dict[str, Any]) -> None:
    """Atomic write: keep the original columns and order, update on_tidal only."""
    fieldnames = list(rows[0].raw.keys()) if rows else [ON_TIDAL_COLUMN]
    with path.open(newline="", encoding="utf-8-sig") as fh:
        sample = fh.readline()
    lineterminator = "\r\n" if "\r\n" in sample else "\n"
    with tempfile.NamedTemporaryFile(
        "w", dir=path.parent, newline="", encoding="utf-8-sig", delete=False
    ) as tmp:
        writer = csv.DictWriter(tmp, fieldnames=fieldnames, lineterminator=lineterminator)
        writer.writeheader()
        for row in rows:
            writer.writerow(dict(row.raw))
        tmp_path = Path(tmp.name)
    os.replace(tmp_path, path)
    detail_path = path.with_suffix(".detail.json")
    detail_path.write_text(json.dumps(details, indent=2, ensure_ascii=False), encoding="utf-8")


def _candidate_dict(track: TidalTrack) -> dict[str, Any]:
    return {
        "id": track.id,
        "title": track.title,
        "artist": track.artist,
        "album": track.album,
        "duration": track.duration_s,
        "isrc": track.isrc,
    }


def _rejected_for(outcome: ResolveOutcome) -> list[dict[str, Any]]:
    """Candidates refused on the way to this outcome, with the reason for each."""
    return [
        {**_candidate_dict(r.track), "reason": r.reason, "detail": r.detail}
        for r in outcome.rejected
    ]


def detail_for(row: Row, outcome: ResolveOutcome) -> dict[str, Any]:
    spotify = {
        "title": row.title,
        "artist": row.artist,
        "album": row.album,
        "year": row.year,
        "isrc": row.isrc or None,
    }
    if outcome.status == "matched" and outcome.match is not None:
        m = outcome.match
        return {
            "spotify": spotify,
            "decision": "y",
            "status": "matched",
            "method": m.method,
            "score": m.score,
            "reason": "",
            "tidal": _candidate_dict(m.track),
            "rejected": _rejected_for(outcome),
        }
    return {
        "spotify": spotify,
        "decision": "n",
        "status": outcome.status,
        "method": None,
        "score": None,
        "reason": outcome.reason,
        "tidal": None,
        "rejected": _rejected_for(outcome),
    }


# -- fixture mode (no Tidal needed) ---------------------------------------------------


class FixtureApi:
    """Canned Tidal responses shaped like the real API mapping."""

    def __init__(self, path: Path) -> None:
        data = json.loads(path.read_text(encoding="utf-8"))
        self.tracks = [self._to_track(t) for t in data.get("tracks", [])]

    @staticmethod
    def _to_track(t: dict[str, Any]) -> TidalTrack:
        artists = tuple(
            str(a.get("name")) if isinstance(a, dict) else str(a)
            for a in (t.get("artists") or [])
            if (a.get("name") if isinstance(a, dict) else a)
        )
        if not artists and t.get("artist"):
            artists = (str(t["artist"]),)
        album = t.get("album") or {}
        album_title = str(album.get("title") or "") if isinstance(album, dict) else ""
        album_artist = ""
        if isinstance(album, dict) and isinstance(album.get("artist"), dict):
            album_artist = str(album["artist"].get("name") or "")
        duration = t.get("duration")
        raw_modes = t.get("audioModes")
        audio_modes = (
            tuple(str(m).strip() for m in raw_modes if isinstance(m, str) and m.strip())
            if isinstance(raw_modes, list)
            else ()
        )
        return TidalTrack(
            id=str(t.get("id") or ""),
            title=str(t.get("title") or ""),
            artists=artists,
            album=album_title,
            album_artist=album_artist or (artists[0] if artists else ""),
            duration_s=int(duration) if duration is not None else None,
            isrc=str(t.get("isrc") or "") or None,
            audio_modes=audio_modes,
        )

    async def by_isrc(self, isrc: str) -> list[TidalTrack]:
        return [t for t in self.tracks if (t.isrc or "").upper() == isrc.upper()]

    async def search(self, query: str, limit: int = 15) -> list[TidalTrack]:
        words = {w.lower() for w in query.split() if w}
        hits = [
            t
            for t in self.tracks
            if words & {w.lower() for w in f"{t.title} {' '.join(t.artists)}".split()}
        ]
        return hits[:limit]


# -- main -----------------------------------------------------------------------------


def build_resolver(args: argparse.Namespace) -> tuple[TidalResolver, TidalApi | None]:
    if args.fixture:
        return TidalResolver(FixtureApi(args.fixture)), None
    tiddl_path = Path(args.tiddl_path or os.environ.get("TIDDL_PATH") or "/data/tiddl")
    proxy = args.proxy or os.environ.get("METAPHORA_DOWNLOAD_PROXY") or None
    auth = TidalAuth(tiddl_path)
    state = auth.state()
    if state.status == "not_signed_in":
        raise SystemExit(f"Tidal is not signed in ({tiddl_path}/auth.json): {state.detail}")
    client = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=10.0),
        proxy=proxy or None,
        follow_redirects=True,
    )
    api = TidalApi(auth, client, country=args.country or None, proxy=proxy)
    return TidalResolver(api, MatcherConfig()), api


async def run(args: argparse.Namespace) -> int:
    if args.csv is None:
        raise SystemExit("csv is required")
    rows = read_rows(args.csv)
    resolver, api = build_resolver(args)
    todo = [r for r in rows if args.force or not (r.raw.get(ON_TIDAL_COLUMN) or "").strip()]
    if args.limit:
        todo = todo[: args.limit]
    details: dict[str, Any] = {}
    detail_path = args.csv.with_suffix(".detail.json")
    if detail_path.exists():
        try:
            loaded = json.loads(detail_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                details = loaded
        except ValueError:
            details = {}

    yes = no = 0
    try:
        for i, row in enumerate(todo, 1):
            try:
                outcome = await resolver.resolve(row.as_track())
            except TidalError as exc:
                text = str(exc).lower()
                if "rate" in text or "429" in text or "too many" in text or "abuse" in text:
                    print(
                        f"Tidal rate limit ({exc}); stopping at row {row.n}. Re-run later.",
                        file=sys.stderr,
                    )
                    break
                print(f"row {row.n}: error {exc}", file=sys.stderr)
                continue
            found = outcome.status == "matched"
            row.raw[ON_TIDAL_COLUMN] = "y" if found else "n"
            details[row.n] = detail_for(row, outcome)
            yes += int(found)
            no += int(not found)
            line = f"({outcome.match.method} {outcome.match.score})" if outcome.match else (
                f"({outcome.reason})"
            )
            print(f"[{i}/{len(todo)}] {row.n} {row.artist} - {row.title}: {'y' if found else 'n'} {line}")
            write_rows(args.csv, rows, details)
            if not args.fixture and args.delay > 0:
                time.sleep(args.delay)
    finally:
        if api is not None:
            await api.http.aclose()

    total = len(rows)
    filled = sum(1 for r in rows if (r.raw.get(ON_TIDAL_COLUMN) or "").strip())
    print(f"\nthis run: {yes} y / {no} n; csv now has {filled}/{total} rows filled.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("csv", type=Path, nargs="?", help="coverage-sample.csv")
    parser.add_argument(
        "--tiddl-path",
        default=None,
        help="tiddl config dir with auth.json (default $TIDDL_PATH or /data/tiddl)",
    )
    parser.add_argument("--proxy", default=None, help="HTTPS proxy for Tidal API calls")
    parser.add_argument("--country", default=None, help="Tidal country code (default from session)")
    parser.add_argument("--limit", type=int, default=0, help="only process N unfilled rows")
    parser.add_argument("--delay", type=float, default=2.0, help="seconds between rows")
    parser.add_argument("--force", action="store_true", help="re-check rows already filled")
    parser.add_argument("--fixture", type=Path, help="canned Tidal responses (tests, no network)")
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
