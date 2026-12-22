"""Album fill groups, album child job metadata, auto-fetch flag, auto-follow

Revision ID: 0010
Revises: 0009
"""

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "album_groups",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("tidal_album_id", sa.String(64), nullable=False),
        sa.Column("title", sa.String(500), nullable=False, server_default=""),
        sa.Column("artist", sa.String(500), nullable=False, server_default=""),
        sa.Column("year", sa.String(16), nullable=True),
        sa.Column("track_total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("in_library", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("paused", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("cancelled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_album_groups_tidal_album_id", "album_groups", ["tidal_album_id"])
    with op.batch_alter_table("downloads", schema=None) as batch_op:
        batch_op.add_column(sa.Column("album_group_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("album", sa.String(500), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("album_artist", sa.String(500), nullable=True))
        batch_op.add_column(sa.Column("album_date", sa.String(32), nullable=True))
        batch_op.add_column(sa.Column("album_total", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("track_number", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("disc_number", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("isrc", sa.String(32), nullable=True))
        batch_op.add_column(sa.Column("duration_ms", sa.Integer(), nullable=True))
        batch_op.add_column(
            sa.Column("auto", sa.Boolean(), nullable=False, server_default=sa.false())
        )
    op.create_index("ix_downloads_album_group_id", "downloads", ["album_group_id"])
    with op.batch_alter_table("playlists", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("auto_followed", sa.Boolean(), nullable=False, server_default=sa.false())
        )


def downgrade() -> None:
    with op.batch_alter_table("playlists", schema=None) as batch_op:
        batch_op.drop_column("auto_followed")
    op.drop_index("ix_downloads_album_group_id", table_name="downloads")
    with op.batch_alter_table("downloads", schema=None) as batch_op:
        batch_op.drop_column("auto")
        batch_op.drop_column("duration_ms")
        batch_op.drop_column("isrc")
        batch_op.drop_column("disc_number")
        batch_op.drop_column("track_number")
        batch_op.drop_column("album_total")
        batch_op.drop_column("album_date")
        batch_op.drop_column("album_artist")
        batch_op.drop_column("album")
        batch_op.drop_column("album_group_id")
    op.drop_index("ix_album_groups_tidal_album_id", table_name="album_groups")
    op.drop_table("album_groups")
