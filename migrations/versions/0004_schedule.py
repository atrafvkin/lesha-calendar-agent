"""Durable encrypted daily schedule state."""

import sqlalchemy as sa
from alembic import op

revision = "0004_schedule"
down_revision = "0003_image_groups"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "schedule_states",
        sa.Column("owner_id", sa.BigInteger(), nullable=False),
        sa.Column("payload_cipher", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["owner_id"], ["owners.id"]),
        sa.PrimaryKeyConstraint("owner_id"),
    )


def downgrade():
    raise RuntimeError("destructive downgrade requires an explicit recovery plan")
