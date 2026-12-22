"""Alembic migrations: upgrading an existing database adds the new columns."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from alembic import command
from alembic.config import Config

DB_DIR = Path(__file__).resolve().parents[1] / "src" / "metaphora" / "db"
NEW_COLUMNS = {"track_number", "disc_number", "album_date", "album_artist", "album_total"}
PROGRESS_COLUMNS = {"bytes_done", "bytes_total_est", "bitrate", "started_at"}


def _config(db_path: Path) -> Config:
    cfg = Config(str(DB_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(DB_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path}")
    return cfg


def _columns(db_path: Path) -> set[str]:
    con = sqlite3.connect(db_path)
    try:
        return {str(r[1]) for r in con.execute("PRAGMA table_info(tracks)")}
    finally:
        con.close()


def _download_columns(db_path: Path) -> set[str]:
    con = sqlite3.connect(db_path)
    try:
        return {str(r[1]) for r in con.execute("PRAGMA table_info(downloads)")}
    finally:
        con.close()


def _tables(db_path: Path) -> set[str]:
    con = sqlite3.connect(db_path)
    try:
        return {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()


def test_migration_0003_adds_track_enrichment_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "old.db"
    cfg = _config(db_path)
    command.upgrade(cfg, "0002")
    assert not NEW_COLUMNS & _columns(db_path)

    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "INSERT INTO tracks (source_id, title, artists, album, method, score, reason, "
            "candidates, first_seen, updated_at) VALUES "
            "('t1', 'Song', '[\"Band\"]', 'Album', 'none', 0.0, '', '[]', "
            "'2026-01-01', '2026-01-01')"
        )
        con.commit()
    finally:
        con.close()

    command.upgrade(cfg, "head")
    assert _columns(db_path) >= NEW_COLUMNS
    assert _download_columns(db_path) >= PROGRESS_COLUMNS
    assert {"users", "sessions", "settings"} <= _tables(db_path)
    con = sqlite3.connect(db_path)
    try:
        row = con.execute(
            "SELECT source_id, track_number, disc_number, album_date, album_artist, album_total "
            "FROM tracks"
        ).fetchone()
    finally:
        con.close()
    assert row == ("t1", None, None, None, None, None)

    command.downgrade(cfg, "0002")
    assert not NEW_COLUMNS & _columns(db_path)
    assert not PROGRESS_COLUMNS & _download_columns(db_path)
    assert not {"users", "sessions", "settings"} & _tables(db_path)


def _pk_columns(db_path: Path, table: str) -> list[str]:
    con = sqlite3.connect(db_path)
    try:
        rows = con.execute(f"PRAGMA table_info({table})").fetchall()
    finally:
        con.close()
    return [str(r[1]) for r in sorted((r for r in rows if r[5]), key=lambda r: r[5])]


def test_migration_0006_download_source_composite_pk(tmp_path: Path) -> None:
    db_path = tmp_path / "old.db"
    cfg = _config(db_path)
    command.upgrade(cfg, "0005")
    con = sqlite3.connect(db_path)
    try:
        con.execute(
            "INSERT INTO downloads (source_id, url, title, artists, quality, status, error, "
            "created_at, updated_at) VALUES "
            "('sp1', 'https://open.spotify.com/track/sp1', 'Song', '[\"Band\"]', 'flac', "
            "'done', '', '2026-01-01', '2026-01-01')"
        )
        con.commit()
    finally:
        con.close()

    command.upgrade(cfg, "head")
    assert {"source", "provider_id", "matched_by", "match_score", "matched_label"} <= (
        _download_columns(db_path)
    )
    assert _pk_columns(db_path, "downloads") == ["source_id", "source"]
    con = sqlite3.connect(db_path)
    try:
        row = con.execute("SELECT source_id, source, status FROM downloads").fetchone()
        assert row == ("sp1", "spotify", "done")
        # Same source_id can now also carry a Tidal row.
        con.execute(
            "INSERT INTO downloads (source_id, source, url, title, artists, quality, status, "
            "error, created_at, updated_at) VALUES "
            "('sp1', 'tidal', 'https://open.spotify.com/track/sp1', 'Song', '[\"Band\"]', "
            "'high', 'queued', '', '2026-01-02', '2026-01-02')"
        )
        con.commit()
        count = con.execute("SELECT COUNT(*) FROM downloads").fetchone()[0]
        assert count == 2
    finally:
        con.close()

    command.downgrade(cfg, "0005")
    assert not {"source", "provider_id", "matched_by"} & _download_columns(db_path)
    assert _pk_columns(db_path, "downloads") == ["source_id"]
    con = sqlite3.connect(db_path)
    try:
        rows = con.execute("SELECT source_id FROM downloads").fetchall()
    finally:
        con.close()
    assert rows == [("sp1",)]


def test_migration_0007_creates_resolve_results_table(tmp_path: Path) -> None:
    db_path = tmp_path / "old.db"
    cfg = _config(db_path)
    command.upgrade(cfg, "0006")
    assert "resolve_results" not in _tables(db_path)

    command.upgrade(cfg, "head")
    assert "resolve_results" in _tables(db_path)
    con = sqlite3.connect(db_path)
    try:
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(resolve_results)")}
    finally:
        con.close()
    assert {
        "source_id",
        "decision",
        "method",
        "score",
        "reason",
        "tidal_id",
        "tidal_title",
        "tidal_artist",
        "tidal_duration_s",
        "tidal_isrc",
        "resolver_version",
        "resolved_at",
        "ignored",
    } <= cols

    command.downgrade(cfg, "0006")
    assert "resolve_results" not in _tables(db_path)


def test_migration_0010_adds_album_groups_and_auto_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "old.db"
    cfg = _config(db_path)
    command.upgrade(cfg, "0009")
    assert "album_groups" not in _tables(db_path)
    assert "auto" not in _download_columns(db_path)
    con = sqlite3.connect(db_path)
    try:
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(playlists)")}
    finally:
        con.close()
    assert "auto_followed" not in cols

    command.upgrade(cfg, "head")
    assert {"album_groups"} <= _tables(db_path)
    assert {
        "album_group_id",
        "album",
        "album_artist",
        "album_date",
        "album_total",
        "track_number",
        "disc_number",
        "isrc",
        "duration_ms",
        "auto",
    } <= _download_columns(db_path)
    con = sqlite3.connect(db_path)
    try:
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(playlists)")}
    finally:
        con.close()
    assert "auto_followed" in cols

    command.downgrade(cfg, "0009")
    assert "album_groups" not in _tables(db_path)
    assert "album_group_id" not in _download_columns(db_path)
