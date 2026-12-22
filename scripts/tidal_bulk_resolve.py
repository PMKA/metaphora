#!/usr/bin/env python3
"""Bulk dry-resolve every missing Spotify track against Tidal (no downloads).

Reads the queueable unmatched playlist tracks from Metaphora's SQLite database
(unmatched tracks with a Spotify URL in an enabled, present playlist and no
manual override, with Spotify's real duration and ISRC) and resolves each one
with the app's resolver unchanged (ISRC sanity check, Dolby Atmos skip, version
and length rules). Each decision is written to the ``resolve_results`` table
(shared with the app's Matches review) and a review CSV plus ``summary.md`` are
written to the output directory; nothing is queued or downloaded.

A re-run skips rows that are already current in the resolve store (same
resolver version and younger than ``--max-age-days``); pass ``--force`` (or
``--fresh``) to resolve them again. Results are also appended to
``<out>/tidal-dry-resolve.state.jsonl``, which is a crash-recovery aid only: a
journaled row that never reached the database is merged in on the next run.
Tidal API requests are spaced to at most ``--max-requests-per-minute``
(default 100) and rate-limit (429/403 abuse) or transient errors are retried
with exponential backoff.

    # login once in the container (operator):
    #   TIDDL_PATH=/data/tiddl tiddl auth login
    python /app/scripts/tidal_bulk_resolve.py --tiddl-path /data/tiddl --out /data/dry-resolve
    python scripts/tidal_bulk_resolve.py --db test.db --out out \\
        --fixture tests/fixtures/tidal_sample.json
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import csv
import io
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

# Repo import: run from the repo root with `uv run python scripts/tidal_bulk_resolve.py ...`
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from metaphora.acquire.resolve_store import (
    RESOLVE_MAX_AGE_DAYS,
    REASON_BUCKETS,
    reason_bucket,
)
from metaphora.acquire.tidal import (
    RESOLVER_VERSION,
    ResolveOutcome,
    TidalApi,
    TidalAuth,
    TidalError,
    TidalRateLimited,
    TidalResolver,
    TidalTrack,
    TidalUnauthorized,
    TidalUnavailable,
)
from metaphora.config import Settings
from metaphora.core.matching import MatcherConfig
from metaphora.db.tables import Track

log = logging.getLogger("tidal_bulk_resolve")

CSV_NAME = "tidal-dry-resolve.csv"
SUMMARY_NAME = "summary.md"
STATE_NAME = "tidal-dry-resolve.state.jsonl"

CSV_FIELDS = [
    "spotify_id",
    "spotify_artist",
    "spotify_title",
    "spotify_album",
    "spotify_duration_s",
    "spotify_isrc",
    "tidal_id",
    "tidal_title",
    "tidal_artist",
    "tidal_duration_s",
    "tidal_isrc",
    "method",
    "score",
    "decision",
    "reason",
    "rejected_1",
    "rejected_2",
]

# The queueable missing set: unmatched tracks with a Spotify URL in at least one
# enabled and present playlist, without a manual override (ignored or pointed at
# a library track). Tracks without a URL cannot be queued by the downloader, so
# the Missing tab shows them but this dry-resolve skips them. Read-only; this
# script never writes to the database.
MISSING_SQL = """
SELECT t.source_id, t.title, t.artists, t.album, t.duration_ms, t.isrc,
       t.url, t.album_artist, t.album_date, t.album_total,
       t.track_number, t.disc_number
FROM tracks AS t
WHERE t.target_id IS NULL
  AND t.url IS NOT NULL AND trim(t.url) != ''
  AND EXISTS (
      SELECT 1
      FROM playlist_tracks AS pt
      JOIN playlists AS p ON p.source_id = pt.playlist_id
      WHERE pt.track_id = t.source_id
        AND p.enabled = 1
        AND p.present = 1
  )
  AND NOT EXISTS (
      SELECT 1
      FROM overrides AS o
      WHERE o.source_id = t.source_id
        AND (o.ignored = 1 OR o.target_id IS NOT NULL)
  )
ORDER BY lower(t.title), t.source_id
"""

REASON_BUCKETS  # noqa: B018 - re-exported for callers of this script; see resolve_store


@dataclass(frozen=True, slots=True)
class MissingTrack:
    source_id: str
    title: str
    artists: tuple[str, ...]
    album: str
    duration_ms: int | None
    isrc: str | None
    url: str | None = None
    album_artist: str | None = None
    album_date: str | None = None
    album_total: int | None = None
    track_number: int | None = None
    disc_number: int | None = None

    def as_track(self) -> Track:
        return Track(
            source_id=self.source_id,
            title=self.title,
            artists=list(self.artists),
            album=self.album,
            duration_ms=self.duration_ms,
            isrc=self.isrc,
            url=self.url,
            album_artist=self.album_artist,
            album_date=self.album_date,
            album_total=self.album_total,
            track_number=self.track_number,
            disc_number=self.disc_number,
        )


@dataclass(slots=True)
class Result:
    """One resolved track, as stored in the journal, the CSV and the resolve store."""

    decision: str  # "match" | "refuse"
    method: str = ""
    score: float | None = None
    reason: str = ""
    tidal: dict[str, Any] | None = None
    rejected: list[dict[str, Any]] = field(default_factory=list)
    resolver_version: int | None = None
    resolved_at: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "method": self.method,
            "score": self.score,
            "reason": self.reason,
            "tidal": self.tidal,
            "rejected": self.rejected,
            "resolver_version": self.resolver_version,
            "resolved_at": self.resolved_at,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Result:
        decision = data.get("decision")
        if decision not in ("match", "refuse"):
            raise ValueError("bad decision")
        score = data.get("score")
        tidal = data.get("tidal")
        rejected = data.get("rejected")
        version = data.get("resolver_version")
        resolved_at = data.get("resolved_at")
        return cls(
            decision=str(decision),
            method=str(data.get("method") or ""),
            score=float(score) if isinstance(score, (int, float)) else None,
            reason=str(data.get("reason") or ""),
            tidal=tidal if isinstance(tidal, dict) else None,
            rejected=[c for c in rejected if isinstance(c, dict)]
            if isinstance(rejected, list)
            else [],
            resolver_version=int(version) if isinstance(version, (int, float)) else None,
            resolved_at=str(resolved_at) if isinstance(resolved_at, str) else None,
        )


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


# -- pacing and retries -------------------------------------------------------------


@dataclass
class RequestPacer:
    """Spaces Tidal requests so no more than ``max_per_minute`` start per minute."""

    max_per_minute: float
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    _next: float = field(default=0.0, init=False)

    @property
    def interval(self) -> float:
        return 60.0 / self.max_per_minute if self.max_per_minute > 0 else 0.0

    async def wait(self) -> None:
        interval = self.interval
        if interval <= 0:
            return
        now = self.clock()
        delay = self._next - now
        if delay > 0:
            await self.sleep(delay)
            now = max(self.clock(), self._next)
        self._next = max(now, self._next) + interval


class PacedTidalApi(TidalApi):
    """TidalApi whose HTTP funnel paces every request and retries rate limits."""

    def __init__(
        self,
        auth: TidalAuth,
        http: httpx.AsyncClient,
        *,
        pacer: RequestPacer,
        max_retries: int = 5,
        backoff_seconds: float = 30.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        **kwargs: Any,
    ) -> None:
        super().__init__(auth, http, **kwargs)
        self.pacer = pacer
        self.max_retries = max(0, max_retries)
        self.backoff_seconds = max(0.0, backoff_seconds)
        self._sleep = sleep

    async def _get_json(
        self,
        url: str,
        params: dict[str, Any],
        *,
        accept: str = "application/json",
        retry_auth: bool = True,
    ) -> dict[str, Any]:
        attempt = 0
        while True:
            await self.pacer.wait()
            try:
                return await super()._get_json(url, params, accept=accept, retry_auth=retry_auth)
            except (TidalUnauthorized, TidalUnavailable):
                raise
            except TidalRateLimited as exc:
                attempt += 1
                if attempt > self.max_retries:
                    raise
                delay = self.backoff_seconds * (2 ** (attempt - 1))
                log.warning(
                    "Tidal rate limit (%s); retry %d/%d in %.0fs",
                    exc,
                    attempt,
                    self.max_retries,
                    delay,
                )
                await self._sleep(delay)
            except TidalError as exc:
                attempt += 1
                if attempt > self.max_retries:
                    raise
                delay = self.backoff_seconds * (2 ** (attempt - 1))
                log.warning(
                    "Tidal request failed (%s); retry %d/%d in %.0fs",
                    exc,
                    attempt,
                    self.max_retries,
                    delay,
                )
                await self._sleep(delay)


def find_tiddl_binary() -> Path | None:
    found = shutil.which("tiddl")
    if found:
        return Path(found)
    packaged = Path("/opt/tiddl/bin/tiddl")
    return packaged if packaged.is_file() else None


# -- database -----------------------------------------------------------------------


def _parse_artists(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return (raw,) if raw.strip() else ()
    if not isinstance(raw, list):
        return ()
    return tuple(str(a) for a in raw if isinstance(a, str) and a.strip())


def load_missing(db_path: Path) -> list[MissingTrack]:
    if not db_path.is_file():
        raise SystemExit(f"database not found: {db_path}")
    uri = f"file:{db_path}?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise SystemExit(f"cannot open database {db_path}: {exc}") from exc
    try:
        con.row_factory = sqlite3.Row
        rows = con.execute(MISSING_SQL).fetchall()
    except sqlite3.Error as exc:
        raise SystemExit(f"cannot read missing tracks from {db_path}: {exc}") from exc
    finally:
        con.close()
    return [
        MissingTrack(
            source_id=str(row["source_id"]),
            title=str(row["title"] or ""),
            artists=_parse_artists(row["artists"]),
            album=str(row["album"] or ""),
            duration_ms=int(row["duration_ms"]) if row["duration_ms"] is not None else None,
            isrc=str(row["isrc"]).strip() if row["isrc"] else None,
            url=str(row["url"]) if row["url"] else None,
            album_artist=str(row["album_artist"]) if row["album_artist"] else None,
            album_date=str(row["album_date"]) if row["album_date"] else None,
            album_total=int(row["album_total"]) if row["album_total"] is not None else None,
            track_number=int(row["track_number"]) if row["track_number"] is not None else None,
            disc_number=int(row["disc_number"]) if row["disc_number"] is not None else None,
        )
        for row in rows
    ]


# -- resolve store in the database ----------------------------------------------------


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")


def _parse_utc(text: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def ensure_resolve_table(db_path: Path) -> None:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        exists = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='resolve_results'"
        ).fetchone()
    except sqlite3.Error as exc:
        raise SystemExit(f"cannot read database {db_path}: {exc}") from exc
    finally:
        con.close()
    if not exists:
        raise SystemExit(
            f"{db_path} has no resolve_results table: start Metaphora once so it migrates the "
            "database, then re-run"
        )


def db_current(
    db_path: Path, *, now: datetime, max_age_days: float, force: bool = False
) -> set[str]:
    """Tracks whose stored decision is current (same resolver version and fresh enough)."""
    if force:
        return set()
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT source_id, resolver_version, resolved_at FROM resolve_results"
        ).fetchall()
    except sqlite3.Error as exc:
        raise SystemExit(f"cannot read resolve_results from {db_path}: {exc}") from exc
    finally:
        con.close()
    cutoff = (now - timedelta(days=max_age_days)) if max_age_days > 0 else None
    current: set[str] = set()
    for source_id, version, resolved_at in rows:
        if version != RESOLVER_VERSION or cutoff is None:
            continue
        at = _parse_utc(resolved_at)
        if at is not None and at >= cutoff:
            current.add(str(source_id))
    return current


def load_db_results(db_path: Path, missing_ids: set[str]) -> dict[str, Result]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            "SELECT source_id, decision, method, score, reason, tidal_id, tidal_title, "
            "tidal_artist, tidal_duration_s, tidal_isrc, resolver_version, resolved_at "
            "FROM resolve_results"
        ).fetchall()
    except sqlite3.Error as exc:
        raise SystemExit(f"cannot read resolve_results from {db_path}: {exc}") from exc
    finally:
        con.close()
    results: dict[str, Result] = {}
    for row in rows:
        source_id = str(row["source_id"])
        if source_id not in missing_ids:
            continue
        tidal = None
        if row["tidal_id"]:
            tidal = {
                "id": str(row["tidal_id"]),
                "title": str(row["tidal_title"] or ""),
                "artist": str(row["tidal_artist"] or ""),
                "duration_s": row["tidal_duration_s"],
                "isrc": row["tidal_isrc"],
            }
        results[source_id] = Result(
            decision=str(row["decision"]),
            method=str(row["method"] or ""),
            score=float(row["score"]) if row["score"] is not None else None,
            reason=str(row["reason"] or ""),
            tidal=tidal,
            resolver_version=int(row["resolver_version"] or 0),
            resolved_at=str(row["resolved_at"]),
        )
    return results


def write_resolution(
    db_path: Path, source_id: str, result: Result, *, resolved_at: datetime
) -> None:
    """Upsert one resolve row; an existing row keeps its ``ignored`` skip flag."""
    tidal = result.tidal or {}
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "INSERT INTO resolve_results (source_id, decision, method, score, reason, tidal_id, "
            "tidal_title, tidal_artist, tidal_duration_s, tidal_isrc, resolver_version, "
            "resolved_at, ignored) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0) "
            "ON CONFLICT(source_id) DO UPDATE SET decision=excluded.decision, "
            "method=excluded.method, score=excluded.score, reason=excluded.reason, "
            "tidal_id=excluded.tidal_id, tidal_title=excluded.tidal_title, "
            "tidal_artist=excluded.tidal_artist, tidal_duration_s=excluded.tidal_duration_s, "
            "tidal_isrc=excluded.tidal_isrc, resolver_version=excluded.resolver_version, "
            "resolved_at=excluded.resolved_at",
            (
                source_id,
                result.decision,
                result.method,
                result.score,
                result.reason[:200],
                str(tidal.get("id")) if tidal.get("id") else None,
                str(tidal.get("title") or "")[:500] or None if tidal else None,
                str(tidal.get("artist") or "")[:500] or None if tidal else None,
                tidal.get("duration_s"),
                str(tidal.get("isrc")) if tidal.get("isrc") else None,
                result.resolver_version or RESOLVER_VERSION,
                _utc_text(resolved_at),
            ),
        )
        con.commit()
    finally:
        con.close()


def merge_journal_into_db(db_path: Path, journal: dict[str, Result], missing_ids: set[str]) -> int:
    """Import current-version journal entries that are missing or newer in the database."""
    if not journal:
        return 0
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        existing = {
            str(r[0]): _parse_utc(r[1])
            for r in con.execute("SELECT source_id, resolved_at FROM resolve_results")
        }
    finally:
        con.close()
    merged = 0
    for source_id, result in journal.items():
        if source_id not in missing_ids or source_id in existing:
            continue
        if result.resolver_version != RESOLVER_VERSION or not result.resolved_at:
            continue
        at = _parse_utc(result.resolved_at)
        if at is None:
            continue
        write_resolution(db_path, source_id, result, resolved_at=at)
        merged += 1
    return merged


# -- results and journal ------------------------------------------------------------


def candidate_dict(track: TidalTrack) -> dict[str, Any]:
    return {
        "id": track.id,
        "title": track.title,
        "artist": track.artist,
        "album": track.album,
        "duration_s": track.duration_s,
        "isrc": track.isrc,
    }


def result_from_outcome(outcome: ResolveOutcome) -> Result:
    rejected = [
        {**candidate_dict(r.track), "reason": r.reason, "detail": r.detail}
        for r in outcome.rejected
    ]
    if outcome.status == "matched" and outcome.match is not None:
        match = outcome.match
        return Result(
            decision="match",
            method=match.method,
            score=round(float(match.score), 1),
            reason="",
            tidal=candidate_dict(match.track),
            rejected=rejected,
        )
    return Result(
        decision="refuse",
        reason=outcome.reason or outcome.status,
        rejected=rejected,
    )


def load_journal(path: Path) -> dict[str, Result]:
    results: dict[str, Result] = {}
    if not path.exists():
        return results
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
            if not isinstance(entry, dict):
                continue
            source_id = str(entry["spotify_id"])
            results[source_id] = Result.from_json(entry)
        except (ValueError, KeyError, TypeError):
            continue
    return results


def append_journal(path: Path, source_id: str, result: Result) -> None:
    entry = {"spotify_id": source_id, **result.to_json()}
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        fh.flush()


# -- CSV and summary ----------------------------------------------------------------


def _seconds_text(duration_ms: int | None) -> str:
    if duration_ms is None:
        return ""
    return f"{duration_ms / 1000:.3f}".rstrip("0").rstrip(".")


def _duration_text(duration_s: Any) -> str:
    if duration_s is None:
        return ""
    value = float(duration_s)
    return str(int(value)) if value.is_integer() else f"{value:g}"


def _score_text(score: float | None) -> str:
    return "" if score is None else f"{score:.1f}"


def condense_rejected(candidate: dict[str, Any]) -> str:
    why = str(candidate.get("reason") or "")
    detail = str(candidate.get("detail") or "")
    if detail and why:
        why = f"{why}: {detail}"
    elif detail:
        why = detail
    return (
        f'{candidate.get("id", "")} "{candidate.get("title", "")}" '
        f"by {candidate.get('artist', '')} "
        f"({_duration_text(candidate.get('duration_s'))}s, "
        f"ISRC {candidate.get('isrc') or '-'}) [{why}]"
    )


def csv_row(track: MissingTrack, result: Result | None) -> dict[str, str]:
    row = {name: "" for name in CSV_FIELDS}
    row.update(
        {
            "spotify_id": track.source_id,
            "spotify_artist": ", ".join(track.artists),
            "spotify_title": track.title,
            "spotify_album": track.album,
            "spotify_duration_s": _seconds_text(track.duration_ms),
            "spotify_isrc": track.isrc or "",
        }
    )
    if result is None:
        return row
    row["decision"] = result.decision
    row["method"] = result.method
    row["score"] = _score_text(result.score)
    row["reason"] = result.reason
    if result.tidal:
        row["tidal_id"] = str(result.tidal.get("id") or "")
        row["tidal_title"] = str(result.tidal.get("title") or "")
        row["tidal_artist"] = str(result.tidal.get("artist") or "")
        row["tidal_duration_s"] = _duration_text(result.tidal.get("duration_s"))
        row["tidal_isrc"] = str(result.tidal.get("isrc") or "")
    for index, rejected in enumerate(result.rejected[:2], start=1):
        row[f"rejected_{index}"] = condense_rejected(rejected)
    return row


def render_csv(missing: list[MissingTrack], results: dict[str, Result]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    for track in missing:
        writer.writerow(csv_row(track, results.get(track.source_id)))
    return buf.getvalue()


def reason_bucket(reason: str) -> str:
    text = (reason or "").strip()
    if text in REASON_BUCKETS:
        return REASON_BUCKETS[text]
    return text.lower().replace(" ", "_") or "unknown"


def _table(title: str, counts: Counter[str], empty: str) -> list[str]:
    lines = [title, "| reason | count |", "|---|---|"]
    if counts:
        for key, count in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
            lines.append(f"| {key} | {count} |")
    else:
        lines.append(f"| {empty} | 0 |")
    return lines


def render_summary(
    missing: list[MissingTrack],
    results: dict[str, Result],
    *,
    elapsed_s: float = 0.0,
    resolved_this_run: int = 0,
    hourly_cap: int = 100,
    track_mb: float = 24.0,
) -> str:
    total = len(missing)
    resolved = [r for m in missing if (r := results.get(m.source_id)) is not None]
    pending = total - len(resolved)
    matches = [r for r in resolved if r.decision == "match"]
    refuses = [r for r in resolved if r.decision == "refuse"]
    methods = Counter(r.method or "unknown" for r in matches)
    fuzzy = methods.get("fuzzy", 0)
    reason_counts = Counter(reason_bucket(r.reason) for r in refuses)
    rejected_counts = Counter(
        str(candidate.get("reason") or "unknown")
        for result in resolved
        for candidate in result.rejected
    )

    dur_gt_1 = dur_gt_3 = dur_gt_5 = dur_missing = 0
    isrc_equal = isrc_differs = isrc_missing_tidal = spotify_no_isrc = 0
    for track in missing:
        result = results.get(track.source_id)
        if result is None or result.decision != "match" or not result.tidal:
            continue
        tidal = result.tidal
        tidal_duration = tidal.get("duration_s")
        if tidal_duration is None or track.duration_ms is None:
            dur_missing += 1
        else:
            delta = abs(track.duration_ms / 1000.0 - float(tidal_duration))
            dur_gt_1 += int(delta > 1.0)
            dur_gt_3 += int(delta > 3.0)
            dur_gt_5 += int(delta > 5.0)
        spotify_isrc = (track.isrc or "").strip().upper()
        tidal_isrc = str(tidal.get("isrc") or "").strip().upper()
        if not spotify_isrc:
            spotify_no_isrc += 1
        elif not tidal_isrc:
            isrc_missing_tidal += 1
        elif spotify_isrc == tidal_isrc:
            isrc_equal += 1
        else:
            isrc_differs += 1

    queued = len(matches)
    download_hours = f"{queued / hourly_cap:.2f} h" if hourly_cap > 0 else "n/a (hourly cap 0)"
    download_size = f"{queued * track_mb / 1000.0:.2f} GB"
    if resolved_this_run > 0 and elapsed_s > 0:
        rows_per_min = resolved_this_run / elapsed_s * 60.0
        projected = (total / rows_per_min / 60.0) if rows_per_min > 0 else 0.0
        pacing = (
            f"{resolved_this_run} rows in {elapsed_s:.1f} s "
            f"({rows_per_min:.1f} rows/min); projected for all {total}: {projected:.2f} h"
        )
    else:
        pacing = "n/a (no rows resolved this session)"

    now_text = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "# Tidal bulk dry-resolve summary",
        "",
        f"Generated: {now_text}",
        f"Unmatched Spotify tracks in database: {total}",
        f"Resolved: {len(resolved)}",
        f"Pending: {pending}",
        "",
        "## Decisions",
        "| decision | count |",
        "|---|---|",
        f"| match | {len(matches)} |",
        f"| refuse | {len(refuses)} |",
        f"| pending | {pending} |",
        f"| total | {total} |",
        "",
        "## Match methods",
        "| method | count |",
        "|---|---|",
        f"| isrc | {methods.get('isrc', 0)} |",
        f"| exact | {methods.get('exact', 0)} |",
        f"| fuzzy | {fuzzy} |",
    ]
    extra_methods = sorted(k for k in methods if k not in ("isrc", "exact", "fuzzy"))
    for method in extra_methods:
        lines.append(f"| {method} | {methods[method]} |")
    lines.extend(
        [
            "",
            f"Fuzzy matches: {fuzzy}",
            "",
            *_table(
                "## Refusal reasons (one per refused track)",
                reason_counts,
                "(none)",
            ),
            "",
            *_table(
                "## Rejected Tidal candidates (every refused candidate on all rows)",
                rejected_counts,
                "(none)",
            ),
            "",
            "## Match sanity: duration and ISRC",
            "| check | count |",
            "|---|---|",
            f"| matches | {len(matches)} |",
            f"| duration differs by > 1 s | {dur_gt_1} |",
            f"| duration differs by > 3 s | {dur_gt_3} |",
            f"| duration differs by > 5 s | {dur_gt_5} |",
            f"| Tidal duration missing | {dur_missing} |",
            f"| ISRC matches | {isrc_equal} |",
            f"| ISRC differs from Spotify | {isrc_differs} |",
            f"| ISRC missing on Tidal (Spotify has one) | {isrc_missing_tidal} |",
            (
                "| ISRC mismatch (differs or missing on Tidal) | "
                f"{isrc_differs + isrc_missing_tidal} |"
            ),
            f"| Spotify has no ISRC (not comparable) | {spotify_no_isrc} |",
            "",
            "## Full-run estimate",
            f"- Tracks that would be queued if only `match` rows are taken: {queued}",
            f"- Download hours at {hourly_cap} tracks/h cap: {download_hours}",
            f"- Download size at {track_mb:g} MB/track: {download_size}",
            f"- Dry-resolve pacing this session: {pacing}",
            (
                "- Note: these counts do not apply the downloader's Navidrome "
                '"already in library" dedup check, so the queue count is an upper bound.'
            ),
            "",
        ]
    )
    return "\n".join(lines)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def write_outputs(
    out_dir: Path,
    missing: list[MissingTrack],
    results: dict[str, Result],
    *,
    elapsed_s: float,
    resolved_this_run: int,
    args: argparse.Namespace,
) -> None:
    _atomic_write_text(out_dir / CSV_NAME, render_csv(missing, results))
    summary = render_summary(
        missing,
        results,
        elapsed_s=elapsed_s,
        resolved_this_run=resolved_this_run,
        hourly_cap=args.hourly_cap,
        track_mb=args.track_mb,
    )
    _atomic_write_text(out_dir / SUMMARY_NAME, summary)


# -- main ---------------------------------------------------------------------------


def build_resolver(args: argparse.Namespace) -> tuple[TidalResolver, TidalApi | None]:
    config = MatcherConfig(fuzzy_min_score=Settings().fuzzy_min_score)
    if args.fixture:
        return TidalResolver(FixtureApi(args.fixture), config), None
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
    api = PacedTidalApi(
        auth,
        client,
        bin_path=find_tiddl_binary,
        tiddl_dir=tiddl_path,
        country=args.country or None,
        proxy=proxy,
        pacer=RequestPacer(args.max_requests_per_min),
        max_retries=args.max_retries,
        backoff_seconds=args.retry_backoff,
    )
    return TidalResolver(api, config), api


async def verify_streamable(args: argparse.Namespace) -> int:
    """Re-check stored matched rows for Tidal streamability and re-resolve flagged ones."""
    db_path = args.db or Path(os.environ.get("METAPHORA_DATA_DIR") or "/data") / "metaphora.db"
    missing = load_missing(db_path)
    by_id = {m.source_id: m for m in missing}
    ensure_resolve_table(db_path)
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT source_id, tidal_id FROM resolve_results "
            "WHERE decision = 'matched' AND tidal_id IS NOT NULL "
            "AND COALESCE(ignored, 0) = 0 ORDER BY source_id"
        ).fetchall()
    finally:
        con.close()
    resolver, api = build_resolver(args)
    if api is None:
        print("--verify-streamable needs a live Tidal API (do not use --fixture)", file=sys.stderr)
        return 2
    total = len(rows)
    if args.limit and args.limit > 0:
        rows = rows[: args.limit]
    checked = flagged = updated = errors = 0
    try:
        for index, (source_id, tidal_id) in enumerate(rows, start=1):
            track = by_id.get(str(source_id))
            if track is None:
                continue
            try:
                copy = await api.track(str(tidal_id))
            except (TidalRateLimited, TidalUnauthorized):
                raise
            except TidalError as exc:
                errors += 1
                print(f"[{index}/{len(rows)}] {source_id}: error ({exc})", file=sys.stderr)
                continue
            checked += 1
            if copy is None or copy.streamable:
                continue
            flagged += 1
            try:
                outcome = await resolver.resolve(track.as_track())
            except (TidalRateLimited, TidalUnauthorized):
                raise
            except TidalError as exc:
                errors += 1
                print(
                    f"[{index}/{len(rows)}] {source_id}: re-resolve error ({exc})", file=sys.stderr
                )
                continue
            result = result_from_outcome(outcome)
            write_resolution(db_path, track.source_id, result, resolved_at=datetime.now(UTC))
            updated += 1
            if updated == 1 or updated % max(1, args.progress_every) == 0:
                new_id = result.tidal.get("id") if result.tidal else None
                print(
                    f"[{index}/{len(rows)}] {source_id}: {tidal_id} not streamable -> "
                    f"{new_id or result.decision}"
                )
    except (TidalRateLimited, TidalUnauthorized) as exc:
        print(f"Stopped early ({exc}); re-run to resume.", file=sys.stderr)
        print(
            f"Checked {checked}/{len(rows)} of {total} matched rows; "
            f"{flagged} not streamable; {updated} updated; {errors} errors"
        )
        return 1
    print(
        f"Checked {checked}/{len(rows)} of {total} matched rows; "
        f"{flagged} not streamable; {updated} updated; {errors} errors"
    )
    return 0


async def run(args: argparse.Namespace) -> int:
    if getattr(args, "verify_streamable", False):
        return await verify_streamable(args)
    db_path = args.db or Path(os.environ.get("METAPHORA_DATA_DIR") or "/data") / "metaphora.db"
    missing = load_missing(db_path)
    missing_ids = {m.source_id for m in missing}
    ensure_resolve_table(db_path)
    out_dir = Path(args.out)
    state_path = out_dir / STATE_NAME
    if args.fresh:
        with contextlib.suppress(FileNotFoundError):
            state_path.unlink()
    journal = load_journal(state_path)
    merged = merge_journal_into_db(db_path, journal, missing_ids)
    if merged:
        print(f"Recovered {merged} journaled result(s) into the resolve store")
    force = bool(getattr(args, "force", False) or getattr(args, "fresh", False))
    current = db_current(
        db_path,
        now=datetime.now(UTC),
        max_age_days=float(getattr(args, "max_age_days", RESOLVE_MAX_AGE_DAYS)),
        force=force,
    )
    results = load_db_results(db_path, missing_ids)
    todo = [m for m in missing if m.source_id not in current]
    todo_run = todo[: args.limit] if args.limit and args.limit > 0 else todo
    already = len(missing) - len(todo)
    print(
        f"Unmatched tracks in database: {len(missing)}; "
        f"already resolved: {already}; to resolve: {len(todo)}"
    )
    if args.limit and args.limit > 0:
        print(f"Resolving at most {len(todo_run)} this run (--limit {args.limit})")

    started = time.monotonic()
    write_outputs(out_dir, missing, results, elapsed_s=0.0, resolved_this_run=0, args=args)
    if not todo_run:
        print("Nothing left to resolve; CSV and summary refreshed.")
        return 0

    resolver, api = build_resolver(args)
    matched = refused = done_this_run = errors = consecutive_errors = 0
    exit_code = 0
    progress_every = max(1, args.progress_every)
    try:
        for index, track in enumerate(todo_run, start=1):
            try:
                outcome = await resolver.resolve(track.as_track())
            except TidalUnauthorized as exc:
                print(
                    f"Stopped at {track.source_id} {track.title!r}: Tidal authorization "
                    f"failed ({exc}). Run `tiddl auth login` in the container and re-run.",
                    file=sys.stderr,
                )
                exit_code = 1
                break
            except TidalRateLimited as exc:
                print(
                    f"Stopped at {track.source_id} {track.title!r}: Tidal rate limit "
                    f"persisted ({exc}). Re-run the same command later to resume.",
                    file=sys.stderr,
                )
                exit_code = 1
                break
            except TidalError as exc:
                # One poison track must not wedge the whole run: log it and move on,
                # leaving it unresolved (and retried on resume). Three in a row means
                # Tidal is probably unreachable, so stop rather than grind through 4.8k.
                errors += 1
                consecutive_errors += 1
                print(
                    f"[{index}/{len(todo_run)}] {track.source_id} {track.title!r}: "
                    f"error ({exc}); not journaled, will retry on resume",
                    file=sys.stderr,
                )
                if consecutive_errors >= 3:
                    print(
                        "Stopped after 3 consecutive Tidal errors. "
                        "Re-run the same command to resume.",
                        file=sys.stderr,
                    )
                    exit_code = 1
                    break
                continue
            consecutive_errors = 0
            result = result_from_outcome(outcome)
            resolved_at = datetime.now(UTC)
            result.resolver_version = RESOLVER_VERSION
            result.resolved_at = resolved_at.isoformat()
            results[track.source_id] = result
            # Journal first (crash recovery), then the shared resolve store.
            append_journal(state_path, track.source_id, result)
            try:
                write_resolution(db_path, track.source_id, result, resolved_at=resolved_at)
            except sqlite3.Error as exc:
                print(
                    f"Stopped at {track.source_id} {track.title!r}: cannot write the resolve "
                    f"store ({exc}). The journal has this row; re-run once the database is "
                    "writable.",
                    file=sys.stderr,
                )
                exit_code = 1
                break
            done_this_run += 1
            if result.decision == "match":
                matched += 1
                label = f"{result.method} {_score_text(result.score)}"
            else:
                refused += 1
                label = result.reason
            artist = ", ".join(track.artists)
            print(
                f"[{index}/{len(todo_run)}] {track.source_id} {artist} - {track.title}: "
                f"{result.decision} ({label})"
            )
            if index % progress_every == 0 or index == len(todo_run):
                elapsed = time.monotonic() - started
                write_outputs(
                    out_dir,
                    missing,
                    results,
                    elapsed_s=elapsed,
                    resolved_this_run=done_this_run,
                    args=args,
                )
                resolved_so_far = sum(1 for m in missing if m.source_id in results)
                rows_per_min = done_this_run / max(elapsed, 1e-9) * 60.0
                print(
                    f"progress: resolved {resolved_so_far}/{len(missing)} "
                    f"(this run {done_this_run}: {matched} match, {refused} refuse); "
                    f"{rows_per_min:.1f} rows/min"
                )
        elapsed = time.monotonic() - started
        write_outputs(
            out_dir,
            missing,
            results,
            elapsed_s=elapsed,
            resolved_this_run=done_this_run,
            args=args,
        )
    except KeyboardInterrupt:
        write_outputs(
            out_dir,
            missing,
            results,
            elapsed_s=time.monotonic() - started,
            resolved_this_run=done_this_run,
            args=args,
        )
        print("\nInterrupted; progress saved. Re-run the same command to resume.", file=sys.stderr)
        return 130
    finally:
        if api is not None:
            await api.http.aclose()

    resolved_total = sum(1 for m in missing if m.source_id in results)
    if errors:
        exit_code = 1
    error_text = f" / {errors} error(s) left unresolved" if errors else ""
    print(
        f"\nthis run: {matched} match / {refused} refuse{error_text}; "
        f"resolved {resolved_total}/{len(missing)}, "
        f"pending {len(missing) - resolved_total}. "
        f"Outputs: {out_dir / CSV_NAME}, {out_dir / SUMMARY_NAME}"
    )
    return exit_code


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Metaphora SQLite database (default $METAPHORA_DATA_DIR/metaphora.db or "
        "/data/metaphora.db)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="output directory for the CSV, summary.md and resume journal",
    )
    parser.add_argument(
        "--tiddl-path",
        default=None,
        help="tiddl config dir with auth.json (default $TIDDL_PATH or /data/tiddl)",
    )
    parser.add_argument("--proxy", default=None, help="HTTPS proxy for Tidal API calls")
    parser.add_argument("--country", default=None, help="Tidal country code (default from session)")
    parser.add_argument(
        "--limit", type=int, default=0, help="resolve at most N not-yet-resolved tracks this run"
    )
    parser.add_argument(
        "--fresh", action="store_true", help="discard the resume journal and re-resolve everything"
    )
    parser.add_argument(
        "--force", action="store_true", help="re-resolve rows that are already current in the store"
    )
    parser.add_argument(
        "--verify-streamable",
        action="store_true",
        help="re-check stored matched rows for Tidal streamability and re-resolve flagged copies",
    )
    parser.add_argument(
        "--max-age-days",
        type=float,
        default=RESOLVE_MAX_AGE_DAYS,
        help="re-resolve stored rows older than N days (default %(default)s; 0 = always stale)",
    )
    parser.add_argument(
        "--max-requests-per-min",
        type=float,
        default=100.0,
        help="Tidal API request pacing ceiling (default and maximum 100; 0 = no pacing)",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=5,
        help="retries per request on rate limit or transient Tidal errors (default 5)",
    )
    parser.add_argument(
        "--retry-backoff",
        type=float,
        default=30.0,
        help="first retry wait in seconds, doubled each retry (default 30)",
    )
    parser.add_argument(
        "--hourly-cap",
        type=int,
        default=int(os.environ.get("METAPHORA_TIDAL_HOURLY_CAP") or 100),
        help="download estimate: Tidal tracks per hour cap (default 100)",
    )
    parser.add_argument(
        "--track-mb",
        type=float,
        default=24.0,
        help="download estimate: MB per track (default 24)",
    )
    parser.add_argument(
        "--progress-every",
        type=int,
        default=100,
        help="rewrite CSV/summary and log a progress count every N tracks (default 100)",
    )
    parser.add_argument("--fixture", type=Path, help="canned Tidal responses (tests, no network)")
    args = parser.parse_args(argv)
    if args.max_requests_per_min < 0:
        parser.error("--max-requests-per-min cannot be negative")
    if args.max_requests_per_min > 100:
        parser.error("--max-requests-per-min cannot exceed 100 (Tidal's request limit)")
    try:
        args.out.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SystemExit(f"cannot create output directory {args.out}: {exc}") from exc
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
