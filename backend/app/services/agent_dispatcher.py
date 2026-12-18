from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.agent import Agent
from app.models.agent_command import AgentCommand
from app.models.device import Device
from app.models.script_task import ScriptTask
from app.repositories.agent_repository import AgentRepository
from app.repositories.agent_command_repository import AgentCommandRepository


class AgentDispatcher:
    """
    Canonical Device → Agent command dispatcher.

    A runtime Agent is never a standalone command target: every command must
    resolve through the Agent's current Device and matching tenant.
    """

    def __init__(self, db: Session):
        self.db = db
        self.agent_repo = AgentRepository(db)
        self.command_repo = AgentCommandRepository(db)

    def _require_canonical_agent(self, agent_id: uuid.UUID) -> Agent:
        agent = self.agent_repo.get(agent_id)
        if agent is None:
            raise ValueError("Agent not found.")
        if (
            not agent.enabled
            or agent.revoked
            or agent.quarantined
            or not agent.approved
            or not agent.trusted
            or agent.registration_state != "approved"
        ):
            raise ValueError("Agent is not approved and trusted for command execution.")
        if not agent.device_id or not agent.tenant_id:
            raise ValueError("Agent is not attached to a tenant-owned Device.")

        device = self.db.scalar(
            select(Device).where(
                Device.id == agent.device_id,
                Device.tenant_id == agent.tenant_id,
            )
        )
        if device is None:
            raise ValueError("Agent canonical Device relationship is invalid.")
        return agent

    def queue_command(
        self,
        *,
        agent_id: uuid.UUID,
        command_type: str,
        payload: dict[str, Any] | None = None,
        requested_by: uuid.UUID | None = None,
        priority: int = 5,
        timeout_seconds: int | None = None,
        requires_reboot: bool = False,
    ) -> AgentCommand:
        agent = self._require_canonical_agent(agent_id)
        command = AgentCommand(
            id=uuid.uuid4(),
            agent_id=agent.id,
            command_type=command_type,
            payload=payload or {},
            priority=priority,
            issued_by=requested_by,
            timeout_seconds=timeout_seconds or agent.command_timeout,
            requires_reboot=requires_reboot,
        )
        command = self.command_repo.create(command)
        self.db.commit()
        self.db.refresh(command)
        return command

    def get_pending_commands(self, agent_id: uuid.UUID) -> list[AgentCommand]:
        self._require_canonical_agent(agent_id)
        return self.command_repo.get_pending_commands(agent_id)

    def mark_sent(self, command_id: uuid.UUID) -> AgentCommand:
        command = self.command_repo.get(command_id)
        if command is None:
            raise ValueError("Command not found.")
        self._require_canonical_agent(command.agent_id)
        self.command_repo.mark_dispatched(command_id)
        self.db.commit()
        self.db.refresh(command)
        return command

    def mark_completed(
        self,
        command_id: uuid.UUID,
        result: dict | None = None,
    ) -> AgentCommand:
        command = self.command_repo.get(command_id)
        if command is None:
            raise ValueError("Command not found.")
        self._require_canonical_agent(command.agent_id)

        if command.started_at is None:
            self.command_repo.mark_running(command_id)

        exit_code = int((result or {}).get("exit_code", 0))
        stdout = (result or {}).get("stdout", "")
        stderr = (result or {}).get("stderr", "")
        self.command_repo.complete(
            command_id,
            exit_code,
            stdout,
            stderr,
            result or {},
        )
        task = self.db.scalar(select(ScriptTask).where(ScriptTask.agent_command_id == command_id))
        if task is not None:
            task.exit_code = exit_code
            task.output = str(stdout or "")[:64000]
            task.error_output = str(stderr or "")[:64000] or None
            now = datetime.now(timezone.utc)
            if exit_code == 0:
                task.status = "success"
                task.completed_at = now
                task.next_retry_at = None
            elif task.attempt_count <= task.max_retries:
                task.status = "retry_wait"
                task.next_retry_at = now + timedelta(
                    seconds=min(300, 15 * (2 ** max(0, task.attempt_count - 1)))
                )
            else:
                task.status = "failed"
                task.completed_at = now
                task.next_retry_at = None
            self.db.add(task)
        self.db.commit()
        self.db.refresh(command)
        return command

    def mark_failed(self, command_id: uuid.UUID, error: str) -> AgentCommand:
        command = self.command_repo.get(command_id)
        if command is None:
            raise ValueError("Command not found.")
        self._require_canonical_agent(command.agent_id)
        self.command_repo.fail(
            command_id,
            error,
            {"error": error, "failed_at": datetime.now(timezone.utc).isoformat()},
        )
        task = self.db.scalar(select(ScriptTask).where(ScriptTask.agent_command_id == command_id))
        if task is not None:
            task.error_output = str(error)[:64000]
            now = datetime.now(timezone.utc)
            if task.attempt_count <= task.max_retries:
                task.status = "retry_wait"
                task.next_retry_at = now + timedelta(
                    seconds=min(300, 15 * (2 ** max(0, task.attempt_count - 1)))
                )
            else:
                task.status = "failed"
                task.completed_at = now
                task.next_retry_at = None
            self.db.add(task)
        self.db.commit()
        self.db.refresh(command)
        return command
