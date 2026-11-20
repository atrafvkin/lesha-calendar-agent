"""durable image album registry, with encrypted members on the request."""

import sqlalchemy as sa
from alembic import op

revision = "0003_image_groups"
down_revision = "0002_event_flow"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "image_groups",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("request_id", sa.String(length=32), nullable=False),
        sa.Column("batch_index", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(["request_id"], ["event_requests.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_image_groups_request_id", "image_groups", ["request_id"], unique=False)


def downgrade():
    raise RuntimeError("destructive downgrade requires an explicit recovery plan")
