"""record the newest lease number of each task

Revision ID: 0005_task_leases
Revises: 0004_capsule_revision_identity
Create Date: 2026-12-27
"""

import sqlalchemy as sa
from alembic import op

revision = "0005_task_leases"
down_revision = "0004_capsule_revision_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "task_leases",
        sa.Column("task_id", sa.String(length=128), primary_key=True),
        sa.Column("project_id", sa.String(length=128), nullable=False),
        sa.Column("subject_id", sa.String(length=128), nullable=False),
        sa.Column("lease", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_task_leases_project_id", "task_leases", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_task_leases_project_id", table_name="task_leases")
    op.drop_table("task_leases")
