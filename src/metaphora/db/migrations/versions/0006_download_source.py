"""download source, provider id and match audit fields

Revision ID: 0006
Revises: 0005

The downloads table becomes keyed by ``(source_id, source)`` so the same
Spotify track can have a Tidal row and a Spotify row (provider fallback).
Existing rows are Spotify rows. Downgrade drops Tidal rows, which is lossy.
"""

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE downloads RENAME TO downloads_old")
    op.create_table(
        "downloads",
        sa.Column("source_id", sa.String(length=200), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False, server_default="spotify"),
        sa.Column("url", sa.String(length=500), nullable=False),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("artists", sa.JSON(), nullable=False),
        sa.Column("quality", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("file_name", sa.String(length=1000), nullable=True),
        sa.Column("bytes_done", sa.Integer(), nullable=True),
        sa.Column("bytes_total_est", sa.Integer(), nullable=True),
        sa.Column("bitrate", sa.Integer(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("provider_id", sa.String(length=200), nullable=True),
        sa.Column("matched_by", sa.String(length=16), nullable=True),
        sa.Column("match_score", sa.Float(), nullable=True),
        sa.Column("matched_label", sa.String(length=500), nullable=True),
        sa.PrimaryKeyConstraint("source_id", "source"),
    )
    op.execute(
        "INSERT INTO downloads (source_id, source, url, title, artists, quality, status, error, "
        "file_name, bytes_done, bytes_total_est, bitrate, started_at, created_at, updated_at) "
        "SELECT source_id, 'spotify', url, title, artists, quality, status, error, "
        "file_name, bytes_done, bytes_total_est, bitrate, started_at, created_at, updated_at "
        "FROM downloads_old"
    )
    op.execute("DROP TABLE downloads_old")
    op.create_index("ix_downloads_status", "downloads", ["status"])
    op.create_index("ix_downloads_source", "downloads", ["source"])


def downgrade() -> None:
    op.execute("ALTER TABLE downloads RENAME TO downloads_old")
    op.create_table(
        "downloads",
        sa.Column("source_id", sa.String(length=200), nullable=False),
        sa.Column("url", sa.String(length=500), nullable=False),
        sa.Column("title", sa.String(length=500), nullable=False),
        sa.Column("artists", sa.JSON(), nullable=False),
        sa.Column("quality", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("file_name", sa.String(length=1000), nullable=True),
        sa.Column("bytes_done", sa.Integer(), nullable=True),
        sa.Column("bytes_total_est", sa.Integer(), nullable=True),
        sa.Column("bitrate", sa.Integer(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("source_id"),
    )
    op.execute(
        "INSERT INTO downloads (source_id, url, title, artists, quality, status, error, "
        "file_name, bytes_done, bytes_total_est, bitrate, started_at, created_at, updated_at) "
        "SELECT source_id, url, title, artists, quality, status, error, "
        "file_name, bytes_done, bytes_total_est, bitrate, started_at, created_at, updated_at "
        "FROM downloads_old WHERE source = 'spotify'"
    )
    op.execute("DROP TABLE downloads_old")
    op.create_index("ix_downloads_status", "downloads", ["status"])
