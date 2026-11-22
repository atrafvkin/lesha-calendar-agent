"""Optional owner Tasks read access, independent of event credentials."""

import sqlalchemy as sa
from alembic import op

revision = "0008_task_access"
down_revision = "0007_pending"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "oauth_states",
        sa.Column("purpose", sa.String(12), nullable=False, server_default="calendar"),
    )
    op.create_table(
        "task_access",
        sa.Column("owner_id", sa.BigInteger(), sa.ForeignKey("owners.id"), primary_key=True),
        sa.Column("account_id", sa.Text(), primary_key=True),
        sa.Column("refresh_cipher", sa.Text(), nullable=False),
        sa.Column("access_cipher", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lists_cipher", sa.Text(), nullable=False),
        sa.Column("write_granted", sa.Boolean(), nullable=False),
        sa.Column("rollover_enabled", sa.Boolean(), nullable=False),
    )


def downgrade():
    raise RuntimeError("destructive downgrade requires an explicit recovery plan")
