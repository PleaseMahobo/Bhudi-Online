"""phase 1 — Tenant → Site → Agent hierarchy (aligned to production)

Revision ID: rmm_phase1_org_site_device_agent
Revises: m7n8o9p0q1r2

Idempotent: safe if already applied via Supabase phase1_hierarchy_foundation.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "rmm_phase1_org_site_device_agent"
down_revision: Union[str, Sequence[str], None] = "m7n8o9p0q1r2"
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


def _has_constraint(name: str) -> bool:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text("SELECT 1 FROM pg_constraint WHERE conname = :n"),
        {"n": name},
    ).fetchall()
    return bool(rows)


def upgrade() -> None:
    # 1) Ensure every tenant has an organization (sites.organization_id is NOT NULL)
    op.execute(
        """
        INSERT INTO organizations (
          id, tenant_id, name, slug, org_type, status, created_at, updated_at
        )
        SELECT
          gen_random_uuid(),
          t.id,
          t.name,
          't-' || replace(t.id::text, '-', ''),
          'client',
          'active',
          now(),
          now()
        FROM tenants t
        WHERE NOT EXISTS (
          SELECT 1 FROM organizations o WHERE o.tenant_id = t.id
        )
        """
    )

    # 2) Default Site per tenant missing sites
    op.execute(
        """
        INSERT INTO sites (
          id, tenant_id, organization_id, name, enabled, created_at, updated_at
        )
        SELECT
          gen_random_uuid(),
          t.id,
          o.id,
          'Default Site',
          true,
          now(),
          now()
        FROM tenants t
        JOIN organizations o ON o.tenant_id = t.id
        WHERE NOT EXISTS (
          SELECT 1 FROM sites s WHERE s.tenant_id = t.id
        )
        """
    )

    # 3) agents.site_id
    if not _has_column("agents", "site_id"):
        op.add_column(
            "agents",
            sa.Column("site_id", postgresql.UUID(as_uuid=True), nullable=True),
        )

    op.execute(
        """
        UPDATE agents a
        SET site_id = sub.site_id
        FROM (
          SELECT DISTINCT ON (s.tenant_id)
            s.tenant_id,
            s.id AS site_id
          FROM sites s
          ORDER BY s.tenant_id,
                   CASE WHEN s.name = 'Default Site' THEN 1 ELSE 0 END,
                   s.created_at
        ) sub
        WHERE a.tenant_id = sub.tenant_id
          AND a.site_id IS NULL
        """
    )

    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM agents WHERE site_id IS NULL) THEN
            RAISE EXCEPTION 'agents.site_id backfill incomplete';
          END IF;
        END $$;
        """
    )

    op.execute("ALTER TABLE agents ALTER COLUMN site_id SET NOT NULL")

    if not _has_constraint("agents_site_id_fkey"):
        op.create_foreign_key(
            "agents_site_id_fkey",
            "agents",
            "sites",
            ["site_id"],
            ["id"],
            ondelete="RESTRICT",
        )

    op.execute("CREATE INDEX IF NOT EXISTS ix_agents_site_id ON agents (site_id)")

    if not _has_constraint("uq_sites_tenant_name"):
        op.create_unique_constraint(
            "uq_sites_tenant_name",
            "sites",
            ["tenant_id", "name"],
        )

    # Optional organization_id on agents (model expects it; nullable)
    if not _has_column("agents", "organization_id"):
        op.add_column(
            "agents",
            sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=True),
        )
        op.execute("CREATE INDEX IF NOT EXISTS ix_agents_organization_id ON agents (organization_id)")
        if not _has_constraint("fk_agents_organization_id_organizations"):
            op.create_foreign_key(
                "fk_agents_organization_id_organizations",
                "agents",
                "organizations",
                ["organization_id"],
                ["id"],
                ondelete="SET NULL",
            )

    op.execute(
        """
        UPDATE agents a
        SET organization_id = o.id
        FROM organizations o
        WHERE a.organization_id IS NULL
          AND a.tenant_id = o.tenant_id
        """
    )


def downgrade() -> None:
    # Non-destructive soft downgrade only for organization_id; site_id stays
    # required in production hierarchy.
    if _has_constraint("fk_agents_organization_id_organizations"):
        op.drop_constraint("fk_agents_organization_id_organizations", "agents", type_="foreignkey")
    op.execute("DROP INDEX IF EXISTS ix_agents_organization_id")
    if _has_column("agents", "organization_id"):
        op.drop_column("agents", "organization_id")
