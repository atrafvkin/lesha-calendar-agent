"""Independent selected dialogue; existing incomplete drafts stay incomplete."""

import sqlalchemy as sa
from alembic import op

revision = "0007_pending"
down_revision = "0006_unread"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "calendar_mutations",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("request_id", sa.String(32), sa.ForeignKey("event_requests.id"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("status", sa.String(30), nullable=False),
        sa.Column("payload_cipher", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("request_id", "revision"),
    )
    op.create_index("ix_calendar_mutations_request_id", "calendar_mutations", ["request_id"])
    op.add_column("owners", sa.Column("active_request_id", sa.String(32), nullable=True))
    op.execute("""update owners set active_request_id = (
        select id from event_requests where owner_id = owners.id
        and status not in ('succeeded', 'cancelled', 'unsupported')
        order by created_at desc limit 1
    )""")


def downgrade():
    raise RuntimeError("destructive downgrade requires an explicit recovery plan")
