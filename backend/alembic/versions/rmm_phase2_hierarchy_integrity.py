"""Enforce tenant/organization/site consistency for canonical Devices.

Revision ID: rmm_phase2_hierarchy_integrity
Revises: rmm_phase1_org_site_device_agent
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "rmm_phase2_hierarchy_integrity"
down_revision: Union[str, Sequence[str], None] = "rmm_phase1_org_site_device_agent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Tenant-scope automation history before exposing it through the control plane.
    op.add_column("automation_log", sa.Column("tenant_id", sa.String(length=36), nullable=True))
    op.create_foreign_key(
        "fk_automation_log_tenant_id_tenants",
        "automation_log", "tenants", ["tenant_id"], ["id"], ondelete="CASCADE",
    )
    op.create_index("ix_automation_log_tenant_id", "automation_log", ["tenant_id"])

    # Add candidate keys required by PostgreSQL composite foreign keys.
    op.create_unique_constraint(
        "uq_organizations_id_tenant_id", "organizations", ["id", "tenant_id"]
    )
    op.create_unique_constraint(
        "uq_sites_id_org_tenant", "sites", ["id", "organization_id", "tenant_id"]
    )

    # Refuse to install constraints over inconsistent historical data.
    # Use scalar SELECTs instead of a DO block so Alembic/SQLAlchemy sends
    # ordinary parameterized statements through every supported driver.
    bind = op.get_bind()
    site_mismatch = bind.execute(sa.text("""
        SELECT EXISTS (
            SELECT 1
            FROM sites s
            LEFT JOIN organizations o ON o.id = s.organization_id
            WHERE o.id IS NULL OR o.tenant_id IS DISTINCT FROM s.tenant_id
        )
    """)).scalar_one()
    if site_mismatch:
        raise RuntimeError("RMM hierarchy preflight failed: Site organization tenant mismatch")

    device_org_mismatch = bind.execute(sa.text("""
        SELECT EXISTS (
            SELECT 1
            FROM devices d
            LEFT JOIN organizations o ON o.id = d.organization_id
            WHERE d.organization_id IS NOT NULL
              AND (o.id IS NULL OR o.tenant_id IS DISTINCT FROM d.tenant_id)
        )
    """)).scalar_one()
    if device_org_mismatch:
        raise RuntimeError("RMM hierarchy preflight failed: Device organization tenant mismatch")

    device_site_mismatch = bind.execute(sa.text("""
        SELECT EXISTS (
            SELECT 1
            FROM devices d
            LEFT JOIN sites s ON s.id = d.site_id
            WHERE d.site_id IS NOT NULL
              AND (
                d.organization_id IS NULL OR s.id IS NULL
                OR s.organization_id IS DISTINCT FROM d.organization_id
                OR s.tenant_id IS DISTINCT FROM d.tenant_id
              )
        )
    """)).scalar_one()
    if device_site_mismatch:
        raise RuntimeError("RMM hierarchy preflight failed: Device Site/Organization/Tenant mismatch")

    op.create_foreign_key(
        "fk_sites_org_tenant_consistent",
        "sites", "organizations",
        ["organization_id", "tenant_id"], ["id", "tenant_id"],
    )
    op.create_foreign_key(
        "fk_devices_org_tenant_consistent",
        "devices", "organizations",
        ["organization_id", "tenant_id"], ["id", "tenant_id"],
    )
    op.create_foreign_key(
        "fk_devices_site_org_tenant_consistent",
        "devices", "sites",
        ["site_id", "organization_id", "tenant_id"],
        ["id", "organization_id", "tenant_id"],
    )
    op.create_check_constraint(
        "ck_devices_org_requires_tenant",
        "devices",
        "organization_id IS NULL OR tenant_id IS NOT NULL",
    )
    op.create_check_constraint(
        "ck_devices_site_requires_org_tenant",
        "devices",
        "site_id IS NULL OR (organization_id IS NOT NULL AND tenant_id IS NOT NULL)",
    )


def downgrade() -> None:
    op.drop_index("ix_automation_log_tenant_id", table_name="automation_log")
    op.drop_constraint("fk_automation_log_tenant_id_tenants", "automation_log", type_="foreignkey")
    op.drop_column("automation_log", "tenant_id")
    op.drop_constraint("ck_devices_site_requires_org_tenant", "devices", type_="check")
    op.drop_constraint("ck_devices_org_requires_tenant", "devices", type_="check")
    op.drop_constraint("fk_devices_site_org_tenant_consistent", "devices", type_="foreignkey")
    op.drop_constraint("fk_devices_org_tenant_consistent", "devices", type_="foreignkey")
    op.drop_constraint("fk_sites_org_tenant_consistent", "sites", type_="foreignkey")
    op.drop_constraint("uq_sites_id_org_tenant", "sites", type_="unique")
    op.drop_constraint("uq_organizations_id_tenant_id", "organizations", type_="unique")
