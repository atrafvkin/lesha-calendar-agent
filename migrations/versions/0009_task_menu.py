"""Persist the last verified Tasks catalogue and menu generation for owner callbacks."""

import sqlalchemy as sa
from alembic import op

revision = "0009_task_menu"
down_revision = "0008_task_access"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("task_access", sa.Column("menu_cipher", sa.Text(), nullable=True))


def downgrade():
    raise RuntimeError("destructive downgrade requires an explicit recovery plan")
