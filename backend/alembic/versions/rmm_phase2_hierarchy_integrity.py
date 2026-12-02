"""enforce canonical Device organization/site/tenant hierarchy

Revision ID: rmm_phase2_hierarchy_integrity
Revises: rmm_phase1_org_site_device_agent

This migration reconciles the legacy minimal sites table with the MSP Site
model, then enforces tenant-consistent composite relationships. Existing rows
that cannot be safely assigned are rejected rather than guessed.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "rmm_phase2_hierarchy_integrity"
down_revision: Union[str, Sequence[str], None] = "rmm_phase1_org_site_device_agent"
branch_labels = None
depends_on = None


def _columns(bind, table_name: str) -> set[str]:
    return {column["name"] for column in sa.inspect(bind).get_columns(table_name)}


def _has_fk(bind, table_name: str, columns: list[str], referred_table: str) -> bool:
    return any(
        fk.get("constrained_columns") == columns
        and fk.get("referred_table") == referred_table
        for fk in sa.inspect(bind).get_foreign_keys(table_name)
    )


def upgrade() -> None:
    bind = op.get_bind()
    site_columns = _columns(bind, "sites")

    # The deployed pre-RMM baseline has historically contained a minimal
    # sites(id) table. Add MSP ownership columns only when absent. Existing
    # populated Sites with no derivable owner stop the migration.
    added_site_tenant = "tenant_id" not in site_columns
    added_site_org = "organization_id" not in site_columns
    if added_site_tenant:
        op.add_column("sites", sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=True))
    if added_site_org:
        op.add_column("sites", sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=True))

    # Derive whichever side is absent from the Organization's 1:1 tenant
    # relationship. This is deterministic because organizations.tenant_id is unique.
    bind.execute(sa.text("""
        UPDATE sites s
        SET tenant_id = o.tenant_id
        FROM organizations o
        WHERE s.organization_id = o.id
          AND s.tenant_id IS NULL
    """))
    bind.execute(sa.text("""
        UPDATE sites s
        SET organization_id = o.id
        FROM organizations o
        WHERE s.tenant_id = o.tenant_id
          AND s.organization_id IS NULL
    """))

    unowned_sites = bind.execute(sa.text("""
        SELECT count(*) FROM sites
        WHERE tenant_id IS NULL OR organization_id IS NULL
    """)).scalar_one()
    if unowned_sites:
        raise RuntimeError(
            f"Refusing hierarchy migration: {unowned_sites} Site row(s) have no safely derivable Tenant/Organization owner."
        )

    if added_site_tenant:
        op.alter_column("sites", "tenant_id", existing_type=postgresql.UUID(as_uuid=True), nullable=False)
    if added_site_org:
        op.alter_column("sites", "organization_id", existing_type=postgresql.UUID(as_uuid=True), nullable=False)

    if not _has_fk(bind, "sites", ["tenant_id"], "tenants"):
        op.create_foreign_key(
            "fk_sites_tenant_id_tenants",
            "sites",
            "tenants",
            ["tenant_id"],
            ["id"],
            ondelete="CASCADE",
        )
    if not _has_fk(bind, "sites", ["organization_id"], "organizations"):
        op.create_foreign_key(
            "fk_sites_organization_id_organizations",
            "sites",
            "organizations",
            ["organization_id"],
            ["id"],
            ondelete="CASCADE",
        )

    invalid_sites = bind.execute(sa.text("""
        SELECT count(*)
        FROM sites s
        JOIN organizations o ON o.id = s.organization_id
        WHERE s.tenant_id IS DISTINCT FROM o.tenant_id
    """)).scalar_one()
    if invalid_sites:
        raise RuntimeError(
            f"Refusing hierarchy migration: {invalid_sites} Site row(s) have an Organization from another tenant."
        )

    invalid_devices = bind.execute(sa.text("""
        SELECT count(*)
        FROM devices d
        LEFT JOIN organizations o
          ON o.id = d.organization_id AND o.tenant_id = d.tenant_id
        LEFT JOIN sites s
          ON s.id = d.site_id
         AND s.organization_id = d.organization_id
         AND s.tenant_id = d.tenant_id
        WHERE (d.organization_id IS NOT NULL AND o.id IS NULL)
           OR (d.site_id IS NOT NULL AND s.id IS NULL)
           OR (d.site_id IS NOT NULL AND d.organization_id IS NULL)
    """)).scalar_one()
    if invalid_devices:
        raise RuntimeError(
            f"Refusing hierarchy migration: {invalid_devices} Device row(s) violate Tenant/Organization/Site ownership."
        )

    unlinked_approved_agents = bind.execute(sa.text("""
        SELECT count(*) FROM agents
        WHERE registration_state = 'approved' AND device_id IS NULL
    """)).scalar_one()
    if unlinked_approved_agents:
        raise RuntimeError(
            f"Refusing hierarchy migration: {unlinked_approved_agents} approved Agent row(s) are not attached to a Device."
        )

    invalid_agents = bind.execute(sa.text("""
        SELECT count(*)
        FROM agents a
        JOIN devices d ON d.id = a.device_id
        WHERE a.tenant_id IS DISTINCT FROM d.tenant_id
           OR (a.organization_id IS DISTINCT FROM d.organization_id)
           OR (a.site_id IS DISTINCT FROM d.site_id)
    """)).scalar_one()
    if invalid_agents:
        raise RuntimeError(
            f"Refusing hierarchy migration: {invalid_agents} Agent row(s) disagree with their canonical Device."
        )

    # Composite unique keys are referenced by the composite foreign keys below.
    op.create_unique_constraint("uq_organizations_id_tenant", "organizations", ["id", "tenant_id"])
    op.create_unique_constraint("uq_sites_id_org_tenant", "sites", ["id", "organization_id", "tenant_id"])
    op.create_unique_constraint("uq_devices_id_tenant", "devices", ["id", "tenant_id"])

    op.create_foreign_key(
        "fk_sites_org_tenant_consistent",
        "sites",
        "organizations",
        ["organization_id", "tenant_id"],
        ["id", "tenant_id"],
    )
    op.create_foreign_key(
        "fk_devices_org_tenant_consistent",
        "devices",
        "organizations",
        ["organization_id", "tenant_id"],
        ["id", "tenant_id"],
    )
    op.create_foreign_key(
        "fk_devices_site_org_tenant_consistent",
        "devices",
        "sites",
        ["site_id", "organization_id", "tenant_id"],
        ["id", "organization_id", "tenant_id"],
    )
    op.create_check_constraint(
        "ck_devices_site_requires_org_tenant",
        "devices",
        "site_id IS NULL OR (organization_id IS NOT NULL AND tenant_id IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_devices_org_requires_tenant",
        "devices",
        "organization_id IS NULL OR tenant_id IS NOT NULL",
    )
    op.create_check_constraint(
        "ck_approved_agents_require_device",
        "agents",
        "registration_state <> 'approved' OR device_id IS NOT NULL",
    )
    op.create_foreign_key(
        "fk_agents_device_tenant_consistent",
        "agents",
        "devices",
        ["device_id", "tenant_id"],
        ["id", "tenant_id"],
    )


def downgrade() -> None:
    op.drop_constraint("fk_agents_device_tenant_consistent", "agents", type_="foreignkey")
    op.drop_constraint("ck_approved_agents_require_device", "agents", type_="check")
    op.drop_constraint("ck_devices_org_requires_tenant", "devices", type_="check")
    op.drop_constraint("ck_devices_site_requires_org_tenant", "devices", type_="check")
    op.drop_constraint("fk_devices_site_org_tenant_consistent", "devices", type_="foreignkey")
    op.drop_constraint("fk_devices_org_tenant_consistent", "devices", type_="foreignkey")
    op.drop_constraint("fk_sites_org_tenant_consistent", "sites", type_="foreignkey")
    op.drop_constraint("uq_devices_id_tenant", "devices", type_="unique")
    op.drop_constraint("uq_sites_id_org_tenant", "sites", type_="unique")
    op.drop_constraint("uq_organizations_id_tenant", "organizations", type_="unique")

    # Keep the ownership columns and their simple foreign keys on downgrade;
    # removing them could destroy real Site ownership metadata.
