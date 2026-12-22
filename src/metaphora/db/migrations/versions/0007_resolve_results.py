"""Resolve results store (one row per Spotify track)

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "resolve_results",
        sa.Column("source_id", sa.String(length=200), nullable=False),
        sa.Column("decision", sa.String(length=16), nullable=False),
        sa.Column("method", sa.String(length=16), nullable=False, server_default=""),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column("reason", sa.String(length=200), nullable=False, server_default=""),
        sa.Column("tidal_id", sa.String(length=200), nullable=True),
        sa.Column("tidal_title", sa.String(length=500), nullable=True),
        sa.Column("tidal_artist", sa.String(length=500), nullable=True),
        sa.Column("tidal_duration_s", sa.Integer(), nullable=True),
        sa.Column("tidal_isrc", sa.String(length=32), nullable=True),
        sa.Column("resolver_version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("resolved_at", sa.DateTime(), nullable=False),
        sa.Column("ignored", sa.Boolean(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("source_id"),
    )


def downgrade() -> None:
    op.drop_table("resolve_results")
