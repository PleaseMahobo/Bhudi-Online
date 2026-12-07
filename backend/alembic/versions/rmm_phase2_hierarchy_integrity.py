"""phase 2 hierarchy integrity placeholder

Revision ID: rmm_phase2_hierarchy_integrity
Revises: rmm_phase2_merge_devices_into_agents

Exists so the migration graph has a stable named head that CI and ops
can merge with rmm_phase2b_widen_alembic_version. Schema changes for
hierarchy integrity are applied idempotently elsewhere (Supabase / phase1).
"""
from typing import Sequence, Union

revision: str = "rmm_phase2_hierarchy_integrity"
down_revision: Union[str, Sequence[str], None] = "rmm_phase2_merge_devices_into_agents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Intentionally empty: keeps a single named branch tip for merge.
    pass


def downgrade() -> None:
    pass
