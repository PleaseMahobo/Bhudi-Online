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


def _has_table(bind, name: str) -> bool:
    return sa.inspect(bind).has_table(name)


def _columns(bind, table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(bind).get_columns(table)}


def _has_fk(bind, table: str, columns: list[str], target: str) -> bool:
    return any(
        fk.get("constrained_columns") == columns and fk.get("referred_table") == target
        for fk in sa.inspect(bind).get_foreign_keys(table)
    )


def _ensure_index(bind, name: str, table: str, columns: list[str]) -> None:
    existing = {item["name"] for item in sa.inspect(bind).get_indexes(table)}
    if name not in existing:
        op.create_index(name, table, columns)


def _ensure_column(bind, table: str, column: sa.Column) -> None:
    if column.name not in _columns(bind, table):
        op.add_column(table, column)


def upgrade() -> None:
    bind = op.get_bind()

    # These tables are part of the new feature, not part of the pre-RMM
    # production baseline. Create them before adding tenant-scoped metadata.
    if not _has_table(bind, "scripts"):
        script_constraints = [
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_scripts_tenant_id_tenants", ondelete="CASCADE"),
        ]
        for local, target, name, ondelete in [
            ("organization_id", "organizations", "fk_scripts_organization_id_organizations", "SET NULL"),
            ("site_id", "sites", "fk_scripts_site_id_sites", "SET NULL"),
            ("created_by", "users", "fk_scripts_created_by_users", "SET NULL"),
        ]:
            if _has_table(bind, target):
                script_constraints.append(sa.ForeignKeyConstraint([local], [f"{target}.id"], name=name, ondelete=ondelete))
        op.create_table(
            "scripts",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("name", sa.Text(), nullable=False),
            sa.Column("description", sa.Text(), nullable=True),
            sa.Column("shell", sa.Text(), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("site_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            *script_constraints,
        )
    else:
        for column in [
            sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("site_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        ]:
            _ensure_column(bind, "scripts", column)
        for name, local, target, ondelete in [
            ("fk_scripts_tenant_id_tenants", "tenant_id", "tenants", "CASCADE"),
            ("fk_scripts_organization_id_organizations", "organization_id", "organizations", "SET NULL"),
            ("fk_scripts_site_id_sites", "site_id", "sites", "SET NULL"),
            ("fk_scripts_created_by_users", "created_by", "users", "SET NULL"),
        ]:
            if _has_table(bind, target) and not _has_fk(bind, "scripts", [local], target):
                op.create_foreign_key(name, "scripts", target, [local], ["id"], ondelete=ondelete)

    _ensure_index(bind, "ix_scripts_tenant_id", "scripts", ["tenant_id"])
    _ensure_index(bind, "ix_scripts_organization_id", "scripts", ["organization_id"])
    _ensure_index(bind, "ix_scripts_site_id", "scripts", ["site_id"])

    # AgentCommand is the durable queue used by the native agent. Some
    # pre-RMM snapshots already have it; the minimal migration fixture does
    # not, so provision the canonical table only when absent.
    if not _has_table(bind, "agent_commands"):
        command_constraints = [
            sa.ForeignKeyConstraint(["agent_id"], ["agents.id"], name="fk_agent_commands_agent_id", ondelete="CASCADE"),
        ]
        if _has_table(bind, "users"):
            command_constraints.append(sa.ForeignKeyConstraint(["issued_by"], ["users.id"], name="fk_agent_commands_issued_by", ondelete="SET NULL"))
        op.create_table(
            "agent_commands",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
            sa.Column("agent_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("issued_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("command_type", sa.Text(), nullable=False),
            sa.Column("payload", sa.JSON(), nullable=False, server_default=sa.text("'{}'::json")),
            sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
            sa.Column("priority", sa.Integer(), nullable=False, server_default="50"),
            sa.Column("queued_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("timeout_seconds", sa.Integer(), nullable=False, server_default="300"),
            sa.Column("result", sa.JSON(), nullable=True),
            sa.Column("stdout", sa.Text(), nullable=True),
            sa.Column("stderr", sa.Text(), nullable=True),
            sa.Column("exit_code", sa.Integer(), nullable=True),
            sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("max_retries", sa.Integer(), nullable=False, server_default="3"),
            sa.Column("acknowledged", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("requires_reboot", sa.Boolean(), nullable=False, server_default=sa.text("false")),
            sa.Column("checksum", sa.Text(), nullable=True),
            *command_constraints,
        )
        _ensure_index(bind, "ix_agent_commands_agent_id", "agent_commands", ["agent_id"])
        _ensure_index(bind, "ix_agent_commands_command_type", "agent_commands", ["command_type"])
        _ensure_index(bind, "ix_agent_commands_status", "agent_commands", ["status"])
        _ensure_index(bind, "ix_agent_commands_priority", "agent_commands", ["priority"])

    if not _has_table(bind, "script_tasks"):
        task_constraints = [
            sa.ForeignKeyConstraint(["script_id"], ["scripts.id"], name="fk_script_tasks_script_id", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["device_id"], ["devices.id"], name="fk_script_tasks_device_id", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_script_tasks_tenant_id", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["agent_command_id"], ["agent_commands.id"], name="fk_script_tasks_agent_command_id", ondelete="SET NULL"),
        ]
        if _has_table(bind, "users"):
            task_constraints.append(sa.ForeignKeyConstraint(["requested_by"], ["users.id"], name="fk_script_tasks_requested_by", ondelete="SET NULL"))
        op.create_table(
            "script_tasks",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("script_id", sa.String(36), nullable=False),
            sa.Column("device_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("agent_command_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("requested_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("max_retries", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("idempotency_key", sa.String(128), nullable=True),
            sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("exit_code", sa.Integer(), nullable=True),
            sa.Column("output", sa.Text(), nullable=True),
            sa.Column("error_output", sa.Text(), nullable=True),
            sa.Column("parameters", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            *task_constraints,
        )
    else:
        for column in [
            sa.Column("agent_command_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("requested_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("max_retries", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("idempotency_key", sa.String(128), nullable=True),
        ]:
            _ensure_column(bind, "script_tasks", column)
        for name, local, target, ondelete in [
            ("fk_script_tasks_agent_command_id", "agent_command_id", "agent_commands", "SET NULL"),
            ("fk_script_tasks_requested_by", "requested_by", "users", "SET NULL"),
        ]:
            if _has_table(bind, target) and not _has_fk(bind, "script_tasks", [local], target):
                op.create_foreign_key(name, "script_tasks", target, [local], ["id"], ondelete=ondelete)

    _ensure_index(bind, "ix_script_tasks_agent_command_id", "script_tasks", ["agent_command_id"])
    _ensure_index(bind, "ix_script_tasks_next_retry_at", "script_tasks", ["next_retry_at"])

    if not _has_table(bind, "script_schedules"):
        schedule_constraints = [
            sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_script_schedules_tenant_id", ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["script_id"], ["scripts.id"], name="fk_script_schedules_script_id", ondelete="CASCADE"),
        ]
        if _has_table(bind, "users"):
            schedule_constraints.append(sa.ForeignKeyConstraint(["created_by"], ["users.id"], name="fk_script_schedules_created_by", ondelete="SET NULL"))
        op.create_table(
            "script_schedules",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("script_id", sa.String(36), nullable=False),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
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
            *schedule_constraints,
        )
    _ensure_index(bind, "ix_script_schedules_due", "script_schedules", ["enabled", "next_run_at"])
    _ensure_index(bind, "ix_script_schedules_tenant_id", "script_schedules", ["tenant_id"])


def downgrade() -> None:
    op.drop_table("script_schedules")
    op.drop_index("ix_script_tasks_next_retry_at", table_name="script_tasks")
    op.drop_index("ix_script_tasks_agent_command_id", table_name="script_tasks")
    op.drop_table("script_tasks")
    op.drop_index("ix_scripts_site_id", table_name="scripts")
    op.drop_index("ix_scripts_organization_id", table_name="scripts")
    op.drop_index("ix_scripts_tenant_id", table_name="scripts")
    op.drop_table("scripts")
