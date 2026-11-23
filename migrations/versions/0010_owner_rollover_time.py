"""Independent local rollover time for each owner."""

import sqlalchemy as sa
from alembic import op

revision = "0010_owner_time"
down_revision = "0009_task_menu"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "owners", sa.Column("rollover_time", sa.String(5), nullable=False, server_default="23:55")
    )


def downgrade():
    raise RuntimeError("destructive downgrade requires an explicit recovery plan")
