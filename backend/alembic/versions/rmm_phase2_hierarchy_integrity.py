"""enforce canonical Device organization/site/tenant hierarchy

Revision ID: rmm_phase2_hierarchy_integrity
Revises: rmm_phase1_org_site_device_agent

The migration intentionally fails when existing rows violate the canonical
ownership model. It does not silently reassign production assets.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "rmm_phase2_hierarchy_integrity"
down_revision: Union[str, Sequence[str], None] = "rmm_phase1_org_site_device_agent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()

    invalid_sites = bind.execute(sa.text("""
        SELECT count(*)
        FROM sites s
        JOIN organizations o ON o.id = s.organization_id
        WHERE s.tenant_id <> o.tenant_id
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

    invalid_agents = bind.execute(sa.text("""
        SELECT count(*)
        FROM agents a
        JOIN devices d ON d.id = a.device_id
        WHERE a.tenant_id <> d.tenant_id
           OR (a.organization_id IS NOT NULL AND a.organization_id <> d.organization_id)
           OR (a.site_id IS NOT NULL AND a.site_id <> d.site_id)
    """)).scalar_one()
    if invalid_agents:
        raise RuntimeError(
            f"Refusing hierarchy migration: {invalid_agents} Agent row(s) disagree with their canonical Device."
        )

    op.create_unique_constraint("uq_organizations_id_tenant", "organizations", ["id", "tenant_id"])
    op.create_unique_constraint("uq_sites_id_org_tenant", "sites", ["id", "organization_id", "tenant_id"])
    op.create_unique_constraint("uq_devices_id_tenant", "devices", ["id", "tenant_id"])

    op.create_foreign_key(
        "fk_sites_org_tenant_consistent", "sites", "organizations",
        ["organization_id", "tenant_id"], ["id", "tenant_id"],
    )
    op.create_foreign_key(
        "fk_devices_org_tenant_consistent", "devices", "organizations",
        ["organization_id", "tenant_id"], ["id", "tenant_id"],
    )
    op.create_foreign_key(
        "fk_devices_site_org_tenant_consistent", "devices", "sites",
        ["site_id", "organization_id", "tenant_id"],
        ["id", "organization_id", "tenant_id"],
    )
    op.create_check_constraint(
        "ck_devices_site_requires_org_tenant", "devices",
        "site_id IS NULL OR (organization_id IS NOT NULL AND tenant_id IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_devices_org_requires_tenant", "devices",
        "organization_id IS NULL OR tenant_id IS NOT NULL",
    )
    op.create_foreign_key(
        "fk_agents_device_tenant_consistent", "agents", "devices",
        ["device_id", "tenant_id"], ["id", "tenant_id"],
    )


def downgrade() -> None:
    op.drop_constraint("fk_agents_device_tenant_consistent", "agents", type_="foreignkey")
    op.drop_constraint("ck_devices_org_requires_tenant", "devices", type_="check")
    op.drop_constraint("ck_devices_site_requires_org_tenant", "devices", type_="check")
    op.drop_constraint("fk_devices_site_org_tenant_consistent", "devices", type_="foreignkey")
    op.drop_constraint("fk_devices_org_tenant_consistent", "devices", type_="foreignkey")
    op.drop_constraint("fk_sites_org_tenant_consistent", "sites", type_="foreignkey")
    op.drop_constraint("uq_devices_id_tenant", "devices", type_="unique")
    op.drop_constraint("uq_sites_id_org_tenant", "sites", type_="unique")
    op.drop_constraint("uq_organizations_id_tenant", "organizations", type_="unique")
