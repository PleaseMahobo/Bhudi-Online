"""preserve the canonical Agent-to-Device control-plane relationship

Revision ID: rmm_phase2_merge_devices
Revises: rmm_phase1_org_site_device_agent

Phase 2 retains Device as the managed resource and Agent as its runtime
identity. This migration deliberately does not copy Device state into Agent
or drop agents.device_id. It validates and enforces the one-to-one link.
"""
from alembic import op
import sqlalchemy as sa

revision = "rmm_phase2_merge_devices"
down_revision = "rmm_phase1_org_site_device_agent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    agent_columns = {column["name"] for column in inspector.get_columns("agents")}
    if "device_id" not in agent_columns:
        raise RuntimeError(
            "Canonical RMM migration requires agents.device_id; refusing to "
            "collapse Agent identities into Device rows."
        )

    foreign_keys = inspector.get_foreign_keys("agents")
    has_device_fk = any(
        fk.get("constrained_columns") == ["device_id"]
        and fk.get("referred_table") == "devices"
        for fk in foreign_keys
    )
    if not has_device_fk:
        op.create_foreign_key(
            "fk_agents_device_id_devices",
            "agents",
            "devices",
            ["device_id"],
            ["id"],
            ondelete="CASCADE",
        )

    indexes = inspector.get_indexes("agents")
    has_unique_device_index = any(
        index.get("unique")
        and index.get("column_names") == ["device_id"]
        for index in indexes
    )
    if not has_unique_device_index:
        op.create_index(
            "ix_agents_device_id",
            "agents",
            ["device_id"],
            unique=True,
        )


def downgrade() -> None:
    # Keep the canonical identity relationship on downgrade. Dropping it
    # would orphan runtime Agents from their managed Devices.
    pass
