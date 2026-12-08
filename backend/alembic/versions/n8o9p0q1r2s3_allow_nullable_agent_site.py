"""Allow agents to enroll before site assignment.

Revision ID: n8o9p0q1r2s3
Revises: m7n8o9p0q1r2
"""
from alembic import op
import sqlalchemy as sa

revision = "n8o9p0q1r2s3"
down_revision = "m7n8o9p0q1r2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Agents may be enrolled before an operator assigns a Site. The ORM model
    # already declares this column nullable; align PostgreSQL with that contract.
    op.alter_column(
        "agents",
        "site_id",
        existing_type=sa.UUID(),
        nullable=True,
        schema="public",
    )


def downgrade() -> None:
    # Intentionally retain nullable semantics: valid unassigned agents may exist,
    # and making this NOT NULL again would require inventing site assignments.
    pass
