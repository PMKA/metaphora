"""track tag enrichment fields

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("tracks", schema=None) as batch_op:
        batch_op.add_column(sa.Column("album_artist", sa.String(length=500), nullable=True))
        batch_op.add_column(sa.Column("album_date", sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column("album_total", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("track_number", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("disc_number", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("tracks", schema=None) as batch_op:
        batch_op.drop_column("disc_number")
        batch_op.drop_column("track_number")
        batch_op.drop_column("album_total")
        batch_op.drop_column("album_date")
        batch_op.drop_column("album_artist")
