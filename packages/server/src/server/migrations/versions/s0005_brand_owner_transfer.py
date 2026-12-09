"""Record the last successful brand ownership handoff."""

import sqlalchemy as sa
from alembic import op

revision = "s0005"
down_revision = "s0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("brands", sa.Column("owner_transfer_id", sa.Uuid()), schema="app")


def downgrade() -> None:
    op.drop_column("brands", "owner_transfer_id", schema="app")
