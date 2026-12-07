"""merge phase2 hierarchy integrity + alembic_version widen heads

Revision ID: rmm_phase2c_merge_hierarchy_heads
Revises: rmm_phase2_hierarchy_integrity, rmm_phase2b_widen_alembic_version
"""
from typing import Sequence, Union

revision: str = "rmm_phase2c_merge_hierarchy_heads"
down_revision: Union[str, Sequence[str], None] = (
    "rmm_phase2_hierarchy_integrity",
    "rmm_phase2b_widen_alembic_version",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
