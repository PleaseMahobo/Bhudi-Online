"""widen alembic_version.version_num for long revision ids

Revision ID: rmm_phase2b_widen_alembic_version
Revises: rmm_phase2_merge_devices_into_agents
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "rmm_phase2b_widen_alembic_version"
down_revision: Union[str, Sequence[str], None] = "rmm_phase2_merge_devices_into_agents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "alembic_version",
        "version_num",
        existing_type=sa.String(length=32),
        type_=sa.String(length=64),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        "alembic_version",
        "version_num",
        existing_type=sa.String(length=64),
        type_=sa.String(length=32),
        existing_nullable=False,
    )
