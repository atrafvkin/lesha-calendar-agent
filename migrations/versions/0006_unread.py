"""Persist unread changes independently of notification messages."""

import sqlalchemy as sa
from alembic import op

revision = "0006_unread"
down_revision = "0005_calendar_default"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "unread_items",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("owner_id", sa.BigInteger(), sa.ForeignKey("owners.id"), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("request_id", sa.String(32), sa.ForeignKey("event_requests.id")),
        sa.Column("payload_cipher", sa.Text(), nullable=False),
        sa.Column("delivery", sa.String(20), nullable=False),
        sa.Column("archived", sa.Boolean(), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_unread_items_owner_id", "unread_items", ["owner_id"])


def downgrade():
    raise RuntimeError("destructive downgrade requires an explicit recovery plan")
