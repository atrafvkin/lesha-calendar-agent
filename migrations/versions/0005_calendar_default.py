"""Stable owner default calendar, no automatic writes or role changes."""

import sqlalchemy as sa
from alembic import op

revision = "0005_calendar_default"
down_revision = "0004_schedule"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("owners", sa.Column("default_calendar_id", sa.Integer(), nullable=True))


def downgrade():
    raise RuntimeError("destructive downgrade requires an explicit recovery plan")
