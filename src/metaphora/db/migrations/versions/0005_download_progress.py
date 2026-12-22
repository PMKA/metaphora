"""download progress columns

Revision ID: 0005
Revises: 0004
"""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("downloads", schema=None) as batch_op:
        batch_op.add_column(sa.Column("bytes_done", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("bytes_total_est", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("bitrate", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("started_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("downloads", schema=None) as batch_op:
        batch_op.drop_column("started_at")
        batch_op.drop_column("bitrate")
        batch_op.drop_column("bytes_total_est")
        batch_op.drop_column("bytes_done")
