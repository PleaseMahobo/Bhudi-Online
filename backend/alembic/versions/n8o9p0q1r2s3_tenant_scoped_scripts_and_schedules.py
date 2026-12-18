"""tenant scoped scripts, durable runs, and schedules

Revision ID: n8o9p0q1r2s3
Revises: m7n8o9p0q1r2
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "n8o9p0q1r2s3"
down_revision: Union[str, Sequence[str], None] = "m7n8o9p0q1r2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    columns = {c["name"] for c in sa.inspect(bind).get_columns("scripts")}
    additions = [
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("site_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    ]
    for column in additions:
        if column.name not in columns:
            op.add_column("scripts", column)

    # Legacy task rows may contain fabricated tenant IDs from the old /automation/run
    # route. Do not infer ownership from them; unowned legacy scripts stay hidden.
    for name, local, target, ondelete in [
        ("fk_scripts_tenant_id_tenants", "tenant_id", "tenants", "CASCADE"),
        ("fk_scripts_organization_id_organizations", "organization_id", "organizations", "SET NULL"),
        ("fk_scripts_site_id_sites", "site_id", "sites", "SET NULL"),
        ("fk_scripts_created_by_users", "created_by", "users", "SET NULL"),
    ]:
        op.create_foreign_key(name, "scripts", target, [local], ["id"], ondelete=ondelete)

    op.create_index("ix_scripts_tenant_id", "scripts", ["tenant_id"])
    op.create_index("ix_scripts_organization_id", "scripts", ["organization_id"])
    op.create_index("ix_scripts_site_id", "scripts", ["site_id"])

    task_columns = {c["name"] for c in sa.inspect(bind).get_columns("script_tasks")}
    task_additions = [
        sa.Column("agent_command_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("requested_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_retries", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
    ]
    for column in task_additions:
        if column.name not in task_columns:
            op.add_column("script_tasks", column)
    op.create_foreign_key("fk_script_tasks_agent_command_id", "script_tasks", "agent_commands", ["agent_command_id"], ["id"], ondelete="SET NULL")
    op.create_foreign_key("fk_script_tasks_requested_by", "script_tasks", "users", ["requested_by"], ["id"], ondelete="SET NULL")
    op.create_index("ix_script_tasks_agent_command_id", "script_tasks", ["agent_command_id"])
    op.create_index("ix_script_tasks_next_retry_at", "script_tasks", ["next_retry_at"])

    op.create_table(
        "script_schedules",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("script_id", sa.String(36), sa.ForeignKey("scripts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("site_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("target_device_ids", sa.JSON(), nullable=False),
        sa.Column("run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("interval_seconds", sa.Integer(), nullable=True),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("max_retries", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("interval_seconds IS NULL OR interval_seconds >= 60", name="ck_script_schedules_interval_minute"),
    )
    op.create_index("ix_script_schedules_due", "script_schedules", ["enabled", "next_run_at"])
    op.create_index("ix_script_schedules_tenant_id", "script_schedules", ["tenant_id"])


def downgrade() -> None:
    op.drop_table("script_schedules")
    op.drop_constraint("fk_script_tasks_requested_by", "script_tasks", type_="foreignkey")
    op.drop_constraint("fk_script_tasks_agent_command_id", "script_tasks", type_="foreignkey")
    op.drop_index("ix_script_tasks_next_retry_at", table_name="script_tasks")
    op.drop_index("ix_script_tasks_agent_command_id", table_name="script_tasks")
    for name in ("idempotency_key", "next_retry_at", "max_retries", "attempt_count", "requested_by", "agent_command_id"):
        op.drop_column("script_tasks", name)
    op.drop_index("ix_scripts_site_id", table_name="scripts")
    op.drop_index("ix_scripts_organization_id", table_name="scripts")
    op.drop_index("ix_scripts_tenant_id", table_name="scripts")
    for name in ("fk_scripts_created_by_users", "fk_scripts_site_id_sites", "fk_scripts_organization_id_organizations", "fk_scripts_tenant_id_tenants"):
        op.drop_constraint(name, "scripts", type_="foreignkey")
    for name in ("is_active", "created_by", "site_id", "organization_id", "tenant_id"):
        op.drop_column("scripts", name)
