from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select

from app.core.access_tiers import require_mfa_for_actions
from app.core.dependencies import current_tenant_user
from app.database.session import get_db
from app.api.v1.endpoints.agent_runtime import (
    CommandCreate,
    RemoteDesktopBody,
    RemoteTerminalBody,
    _agents,
    _platform_metadata,
    _require_agent_token,
)
from app.models.agent import Agent
from app.models.device import Device
from app.models.agent_command import AgentCommand
from app.models.user import User
from app.services.agent_dispatcher import AgentDispatcher
from app.services.device_access_service import DeviceAccessService
from app.services.remote_access_service import RemoteAccessService

router = APIRouter(prefix="/runtime", tags=["agent-runtime-portal"])


def _tenant_agent(agent_id: str, user: User, db):
    try:
        parsed_id = uuid.UUID(agent_id)
    except (TypeError, ValueError):
        raise HTTPException(status_code=404, detail="Agent not found")

    _device, agent = DeviceAccessService(db).require_agent_access(user, parsed_id)
    runtime = _agents.get(str(agent.id), {})
    return {
        **runtime,
        "agent_id": str(agent.id),
        "tenant_id": str(agent.tenant_id),
        "hostname": agent.hostname,
        "platform": agent.platform or runtime.get("platform"),
        "status": agent.status,
        "supportable": runtime.get("supportable", True),
    }


def _is_supportable(agent: dict) -> bool:
    if agent.get("supportable") is False:
        return False
    if agent.get("status") == "unlicensed":
        return False
    return True


@router.get("/agents")
def list_runtime_agents(
    user=Depends(current_tenant_user),
    include_unlicensed: bool = False,
    db=Depends(get_db),
):
    tenant_ids = DeviceAccessService(db).authorized_tenant_ids(user)
    if not tenant_ids:
        return {"agents": [], "count": 0}
    agents = db.scalars(
        select(Agent)
        .join(Device, (Device.id == Agent.device_id) & (Device.tenant_id == Agent.tenant_id))
        .where(Agent.tenant_id.in_(tenant_ids))
        .order_by(Agent.last_seen.desc())
    ).all()
    result = []
    for row in agents:
        runtime = _agents.get(str(row.id), {})
        item = {
            **runtime,
            "agent_id": str(row.id),
            "tenant_id": str(row.tenant_id),
            "device_id": str(row.device_id),
            "hostname": row.hostname,
            "platform": row.platform,
            "status": row.status,
            "agent_version": row.agent_version,
            "last_seen": row.last_seen.isoformat() if row.last_seen else None,
            "registration_state": row.registration_state,
            "approved": row.approved,
            "trusted": row.trusted,
        }
        if include_unlicensed or _is_supportable(item):
            result.append(item)
    return {"agents": result, "count": len(result)}


@router.get("/agents/{agent_id}")
def agent_details(agent_id: str, user=Depends(current_tenant_user), db=Depends(get_db)):
    agent = _tenant_agent(agent_id, user, db)
    if not _is_supportable(agent):
        raise HTTPException(status_code=404, detail="Agent not found")
    return agent


@router.get("/agents/{agent_id}/platform")
def agent_platform(agent_id: str, user=Depends(current_tenant_user), db=Depends(get_db)):
    agent = _tenant_agent(agent_id, user, db)
    if not _is_supportable(agent):
        raise HTTPException(status_code=404, detail="Agent not found")
    return {"agent_id": agent_id, "platform": agent.get("platform"), **_platform_metadata(agent.get("platform"))}


@router.post("/agents/{agent_id}/commands")
def create_command(
    agent_id: str,
    body: CommandCreate,
    _mfa_user=Depends(require_mfa_for_actions),
    user=Depends(current_tenant_user),
    db=Depends(get_db),
):
    agent = _tenant_agent(agent_id, user, db)
    if not _is_supportable(agent):
        raise HTTPException(status_code=403, detail="Device is not supportable under your current seat limit")

    command = AgentDispatcher(db).queue_command(
        agent_id=uuid.UUID(agent["agent_id"]),
        command_type="shell",
        payload={"command": body.command, "shell": body.shell},
        requested_by=user.id,
        priority=50,
        timeout_seconds=300,
    )
    return {
        "id": str(command.id),
        "command_id": str(command.id),
        "agent_id": str(command.agent_id),
        "command": body.command,
        "shell": body.shell,
        "status": command.status,
        "retry_count": command.retry_count,
        "created_at": command.queued_at.isoformat() if command.queued_at else datetime.now(timezone.utc).isoformat(),
    }


@router.get("/agents/{agent_id}/commands")
def command_history(agent_id: str, user=Depends(current_tenant_user), db=Depends(get_db)):
    agent = _tenant_agent(agent_id, user, db)
    if not _is_supportable(agent):
        raise HTTPException(status_code=404, detail="Agent not found")
    commands = db.scalars(
        select(AgentCommand)
        .where(AgentCommand.agent_id == uuid.UUID(agent["agent_id"]))
        .order_by(AgentCommand.queued_at.desc())
    ).all()
    return {"commands": [
        {
            "id": str(command.id),
            "command_id": str(command.id),
            "agent_id": str(command.agent_id),
            "command_type": command.command_type,
            "payload": command.payload,
            "status": command.status,
            "priority": command.priority,
            "queued_at": command.queued_at.isoformat() if command.queued_at else None,
            "result": command.result,
            "stdout": command.stdout,
            "stderr": command.stderr,
            "exit_code": command.exit_code,
        }
        for command in commands
    ]}


@router.get("/agents/{agent_id}/commands/pending")
def agent_pending_commands(
    agent_id: str,
    agent_token: str | None = None,
    authorization: str | None = Header(default=None),
    db=Depends(get_db),
):
    # Prefer bearer auth; retain the query parameter only for old agents during
    # the protocol transition. New native agents never send credentials in URLs.
    scheme, _, bearer = (authorization or "").partition(" ")
    runtime_token = bearer.strip() if scheme.lower() == "bearer" else agent_token
    _require_agent_token(agent_id, runtime_token)
    try:
        commands = AgentDispatcher(db).get_pending_commands(uuid.UUID(agent_id))
        dispatcher = AgentDispatcher(db)
        response = []
        for command in commands:
            dispatcher.mark_sent(command.id)
            response.append({
                "id": str(command.id),
                "command_id": str(command.id),
                "command": "",
                "shell": False,
                "command_type": command.command_type,
                "payload": command.payload if isinstance(command.payload, dict) else {},
                "status": command.status,
                "priority": command.priority,
                "timeout_seconds": command.timeout_seconds,
            })
        return {"commands": response}
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=403, detail="Agent is not attached to an authorized Device") from exc


@router.get("/agents/{agent_id}/commands/{command_id}")
def command_details(agent_id: str, command_id: str, user=Depends(current_tenant_user), db=Depends(get_db)):
    agent = _tenant_agent(agent_id, user, db)
    if not _is_supportable(agent):
        raise HTTPException(status_code=404, detail="Agent not found")
    try:
        command_uuid = uuid.UUID(command_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Command not found")
    command = db.scalar(
        select(AgentCommand).where(
            AgentCommand.id == command_uuid,
            AgentCommand.agent_id == uuid.UUID(agent["agent_id"]),
        )
    )
    if command is None:
        raise HTTPException(status_code=404, detail="Command not found")
    return {
        "id": str(command.id),
        "command_id": str(command.id),
        "agent_id": str(command.agent_id),
        "command_type": command.command_type,
        "payload": command.payload,
        "status": command.status,
        "result": command.result,
        "stdout": command.stdout,
        "stderr": command.stderr,
        "exit_code": command.exit_code,
    }


@router.post("/remote/desktop")
def remote_desktop(
    body: RemoteDesktopBody,
    _mfa_user=Depends(require_mfa_for_actions),
    user=Depends(current_tenant_user),
    db=Depends(get_db),
):
    agent = _tenant_agent(body.agent_id, user, db)
    if not _is_supportable(agent):
        raise HTTPException(status_code=403, detail="Device is not supportable under your current seat limit")
    service = RemoteAccessService(db, user)
    agent_id = uuid.UUID(agent["agent_id"])
    session = service.create_interactive_session(
        agent_id=agent_id,
        session_type="desktop",
        metadata=body.model_dump(exclude={"agent_id"}),
    )
    command = service.queue_operation(
        agent_id=agent_id,
        operation="remote_desktop",
        payload={
            **body.model_dump(exclude={"agent_id"}),
            "session_id": session.session_id,
            "session_type": "desktop",
        },
        priority=90,
        timeout_seconds=1800,
        requested_by=user.id,
    )
    service.attach_session_to_command(session.session_id, command.id)
    return {
        "session_id": session.session_id,
        "command_id": str(command.id),
        "session_type": "desktop",
        "stream_path": f"/api/v1/remote-access/sessions/{session.session_id}/dashboard",
        "status": session.status,
    }


@router.post("/remote/terminal")
def remote_terminal(
    body: RemoteTerminalBody,
    _mfa_user=Depends(require_mfa_for_actions),
    user=Depends(current_tenant_user),
    db=Depends(get_db),
):
    agent = _tenant_agent(body.agent_id, user, db)
    if not _is_supportable(agent):
        raise HTTPException(status_code=403, detail="Device is not supportable under your current seat limit")
    service = RemoteAccessService(db, user)
    agent_id = uuid.UUID(agent["agent_id"])
    session = service.create_interactive_session(
        agent_id=agent_id,
        session_type="terminal",
        metadata=body.model_dump(exclude={"agent_id"}),
    )
    command = service.queue_operation(
        agent_id=agent_id,
        operation="remote_terminal",
        payload={
            **body.model_dump(exclude={"agent_id"}),
            "session_id": session.session_id,
            "session_type": "terminal",
        },
        priority=80,
        timeout_seconds=1800,
        requested_by=user.id,
    )
    service.attach_session_to_command(session.session_id, command.id)
    return {
        "session_id": session.session_id,
        "command_id": str(command.id),
        "session_type": "terminal",
        "stream_path": f"/api/v1/remote-access/sessions/{session.session_id}/dashboard",
        "status": session.status,
    }
