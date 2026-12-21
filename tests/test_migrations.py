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
