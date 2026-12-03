"""phase 2 — merge useful devices fields into agents; drop agents.device_id

Revision ID: rmm_phase2_merge_devices_into_agents
Revises: rmm_phase1_org_site_device_agent

Keeps the devices table (many child FKs still point at it). Agents become
the sole identity for enrollment/runtime; devices remain a projection.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "rmm_phase2_merge_devices_into_agents"
down_revision: Union[str, Sequence[str], None] = "rmm_phase1_org_site_device_agent"
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = :t AND column_name = :c"
        ),
        {"t": table, "c": column},
    ).fetchall()
    return bool(rows)


def upgrade() -> None:
    if not _has_column("agents", "consecutive_misses"):
        op.add_column(
            "agents",
            sa.Column("consecutive_misses", sa.Integer(), server_default="0", nullable=False),
        )
    if not _has_column("agents", "missed_heartbeats"):
        op.add_column(
            "agents",
            sa.Column("missed_heartbeats", sa.Integer(), server_default="0", nullable=False),
        )

    # Merge linked device telemetry into agents where agent side is empty
    op.execute(
        """
        UPDATE agents a
        SET
          consecutive_misses = COALESCE(a.consecutive_misses, d.consecutive_misses, 0),
          missed_heartbeats = COALESCE(a.missed_heartbeats, d.missed_heartbeats, 0),
          health_score = CASE
            WHEN a.health_score IS NULL OR a.health_score = 100 THEN COALESCE(d.health_score, a.health_score, 100)
            ELSE a.health_score
          END,
          ip_address = COALESCE(a.ip_address, d.ip_address, d.ip),
          agent_version = COALESCE(a.agent_version, d.agent_version, d.version),
          operating_system = COALESCE(a.operating_system, d.os),
          memory_total_mb = COALESCE(a.memory_total_mb, d.ram),
          disk_total_gb = COALESCE(a.disk_total_gb, d.disk)
        FROM devices d
        WHERE a.device_id = d.id
        """
    )

    # Ensure every agent still has a matching devices row for legacy child tables
    op.execute(
        """
        INSERT INTO devices (
          id, tenant_id, hostname, status, agent_version, version,
          health_score, consecutive_misses, missed_heartbeats,
          ip_address, ip, last_seen, created_at
        )
        SELECT
          a.id,
          a.tenant_id,
          a.hostname,
          a.status,
          a.agent_version,
          a.agent_version,
          a.health_score,
          COALESCE(a.consecutive_misses, 0),
          COALESCE(a.missed_heartbeats, 0),
          a.ip_address,
          a.ip_address,
          a.last_seen,
          COALESCE(a.registered_at, now())
        FROM agents a
        WHERE NOT EXISTS (SELECT 1 FROM devices d WHERE d.id = a.id)
           AND NOT EXISTS (
             SELECT 1 FROM devices d2 WHERE a.device_id IS NOT NULL AND d2.id = a.device_id
           )
        """
    )

    # Drop agents → devices link
    op.execute("ALTER TABLE agents DROP CONSTRAINT IF EXISTS agents_device_id_fkey")
    op.execute("DROP INDEX IF EXISTS ix_agents_device_id")
    if _has_column("agents", "device_id"):
        op.drop_column("agents", "device_id")


def downgrade() -> None:
    if not _has_column("agents", "device_id"):
        op.add_column(
            "agents",
            sa.Column("device_id", sa.Uuid(), nullable=True),
        )
        op.create_foreign_key(
            "agents_device_id_fkey",
            "agents",
            "devices",
            ["device_id"],
            ["id"],
            ondelete="CASCADE",
        )
    # Do not drop consecutive_misses / missed_heartbeats on downgrade
