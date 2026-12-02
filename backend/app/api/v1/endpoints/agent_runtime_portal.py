from __future__ import annotations

from datetime import datetime, timezone
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.orm import Session

from app.core.access_tiers import require_mfa_for_actions
from app.core.dependencies import current_tenant_user
from app.database.session import get_db
from app.models.agent import Agent
from app.models.agent_command import AgentCommand
from app.models.device import Device
from app.models.user import User
from app.api.v1.endpoints.agent_runtime import (
    CommandCreate,
    RemoteDesktopBody,
    RemoteTerminalBody,
    _agents,
    _platform_metadata,
    _translate_command,
    _require_agent_token,
)
from app.services.agent_auth_service import bearer_token
from app.services.agent_dispatcher import AgentDispatcher
from app.services.device_access_service import DeviceAccessService
from app.services.remote_access_service import RemoteAccessService

router = APIRouter(prefix="/runtime", tags=["agent-runtime-portal"])


def _tenant_agent(agent_id: str, user: User, db: Session) -> tuple[Device, Agent, dict]:
    if user.tenant_id is None:
        raise HTTPException(status_code=403, detail="Tenant association required")
    try:
        device, agent = DeviceAccessService(db).get_device_for_agent(
            agent_id=uuid.UUID(agent_id),
            tenant_id=user.tenant_id,
        )
    except ValueError:
        raise HTTPException(status_code=404, detail="Device agent unavailable")
    runtime = _agents.get(agent_id) or {}
    # The persistent Device/Agent relationship owns identity and tenancy.
    view = {
        **runtime,
        "agent_id": str(agent.id),
        "device_id": str(device.id),
        "tenant_id": str(device.tenant_id),
        "hostname": device.hostname or agent.hostname,
        "platform": agent.platform,
        "agent_version": agent.agent_version,
        "status": agent.status,
        "supportable": runtime.get("supportable", True),
    }
    return device, agent, view


def _is_supportable(agent: dict) -> bool:
    return agent.get("supportable") is not False and agent.get("status") != "unlicensed"


@router.get("/agents")
def list_runtime_agents(
    user: User = Depends(current_tenant_user),
    include_unlicensed: bool = False,
    db: Session = Depends(get_db),
):
    if user.tenant_id is None:
        raise HTTPException(status_code=403, detail="Tenant association required")
    rows = (
        db.query(Device, Agent)
        .join(Agent, Agent.device_id == Device.id)
        .filter(Device.tenant_id == user.tenant_id)
        .all()
    )
    agents = []
    for device, agent in rows:
        runtime = _agents.get(str(agent.id)) or {}
        item = {
            **runtime,
            "agent_id": str(agent.id),
            "device_id": str(device.id),
            "tenant_id": str(device.tenant_id),
            "hostname": device.hostname or agent.hostname,
            "platform": agent.platform,
            "agent_version": agent.agent_version,
            "status": agent.status,
            "last_seen": agent.last_seen.isoformat() if agent.last_seen else None,
            "supportable": runtime.get("supportable", True),
        }
        if include_unlicensed or _is_supportable(item):
            agents.append(item)
    return {"agents": agents, "count": len(agents)}


@router.get("/agents/{agent_id}")
def agent_details(
    agent_id: str,
    user: User = Depends(current_tenant_user),
    db: Session = Depends(get_db),
):
    _device, _agent, view = _tenant_agent(agent_id, user, db)
    if not _is_supportable(view):
        raise HTTPException(status_code=404, detail="Agent not found")
    return view


@router.get("/agents/{agent_id}/platform")
def agent_platform(
    agent_id: str,
    user: User = Depends(current_tenant_user),
    db: Session = Depends(get_db),
):
    _device, agent, view = _tenant_agent(agent_id, user, db)
    if not _is_supportable(view):
        raise HTTPException(status_code=404, detail="Agent not found")
    return {"agent_id": agent_id, "platform": agent.platform, **_platform_metadata(agent.platform)}


@router.post("/agents/{agent_id}/commands")
def create_command(
    agent_id: str,
    body: CommandCreate,
    _mfa_user=Depends(require_mfa_for_actions),
    user: User = Depends(current_tenant_user),
    db: Session = Depends(get_db),
):
    device, agent, view = _tenant_agent(agent_id, user, db)
    if not _is_supportable(view):
        raise HTTPException(status_code=403, detail="Device is not supportable under your current seat limit")
    command = AgentDispatcher(db).queue_command(
        agent_id=agent.id,
        tenant_id=user.tenant_id,
        requested_by=user.id,
        command_type="shell",
        payload={
            "command": body.command,
            "shell": body.shell,
            "device_id": str(device.id),
            "execution_profile": {
                **_platform_metadata(agent.platform),
                "platform": agent.platform,
                "translated_command": _translate_command(agent.platform, body.command),
            },
        },
        priority=50,
    )
    return {
        "id": str(command.id),
        "command_id": str(command.id),
        "agent_id": str(agent.id),
        "device_id": str(device.id),
        "command": body.command,
        "shell": body.shell,
        "execution_profile": command.payload.get("execution_profile") if isinstance(command.payload, dict) else None,
        "status": command.status,
        "created_at": command.queued_at.isoformat() if command.queued_at else None,
    }


@router.get("/agents/{agent_id}/commands")
def command_history(
    agent_id: str,
    user: User = Depends(current_tenant_user),
    db: Session = Depends(get_db),
):
    _device, agent, view = _tenant_agent(agent_id, user, db)
    if not _is_supportable(view):
        raise HTTPException(status_code=404, detail="Agent not found")
    commands = (
        db.query(AgentCommand)
        .filter(AgentCommand.agent_id == agent.id)
        .order_by(AgentCommand.queued_at.desc())
        .limit(200)
        .all()
    )
    return {"commands": [
        {
            "id": str(command.id),
            "command_id": str(command.id),
            "agent_id": str(command.agent_id),
            "command_type": command.command_type,
            "payload": command.payload,
            "status": command.status,
            "priority": command.priority,
            "created_at": command.queued_at.isoformat() if command.queued_at else None,
            "completed_at": command.completed_at.isoformat() if command.completed_at else None,
            "result": command.result,
            "retry_count": command.retry_count,
        }
        for command in commands
    ]}


# Agent polling remains a machine-authenticated endpoint, but the credential
# must resolve to an enabled Agent attached to a canonical Device.
@router.get("/agents/{agent_id}/commands/pending")
def agent_pending_commands(
    agent_id: str,
    agent_token: str | None = None,
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    _require_agent_token(agent_id, bearer_token(authorization) or agent_token, db)
    dispatcher = AgentDispatcher(db)
    persistent = dispatcher.get_pending_commands(uuid.UUID(agent_id))
    commands = []
    for command in persistent:
        commands.append({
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
    return {"commands": commands}


@router.get("/agents/{agent_id}/commands/{command_id}")
def command_details(
    agent_id: str,
    command_id: str,
    user: User = Depends(current_tenant_user),
    db: Session = Depends(get_db),
):
    _device, agent, view = _tenant_agent(agent_id, user, db)
    if not _is_supportable(view):
        raise HTTPException(status_code=404, detail="Agent not found")
    try:
        command_uuid = uuid.UUID(command_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Command not found")
    command = db.query(AgentCommand).filter(
        AgentCommand.id == command_uuid,
        AgentCommand.agent_id == agent.id,
    ).one_or_none()
    if command is None:
        raise HTTPException(status_code=404, detail="Command not found")
    command_payload = command.payload if isinstance(command.payload, dict) else {}
    return {
        "id": str(command.id),
        "command_id": str(command.id),
        "agent_id": str(command.agent_id),
        "command_type": command.command_type,
        "payload": command_payload,
        "command": command_payload.get("command"),
        "shell": command_payload.get("shell"),
        "execution_profile": command_payload.get("execution_profile"),
        "status": command.status,
        "result": command.result,
        "stdout": command.stdout,
        "stderr": command.stderr,
        "exit_code": command.exit_code,
        "retry_count": command.retry_count,
    }


@router.post("/remote/desktop")
def remote_desktop(
    body: RemoteDesktopBody,
    _mfa_user=Depends(require_mfa_for_actions),
    user: User = Depends(current_tenant_user),
    db: Session = Depends(get_db),
):
    _device, agent, view = _tenant_agent(body.agent_id, user, db)
    if not _is_supportable(view):
        raise HTTPException(status_code=403, detail="Device is not supportable under your current seat limit")
    service = RemoteAccessService(db)
    session = service.create_interactive_session(
        agent_id=agent.id,
        tenant_id=user.tenant_id,
        session_type="desktop",
        metadata=body.model_dump(exclude={"agent_id"}),
    )
    command = service.queue_operation(
        agent_id=agent.id,
        tenant_id=user.tenant_id,
        requested_by=user.id,
        operation="remote_desktop",
        payload={
            **body.model_dump(exclude={"agent_id"}),
            "session_id": session.session_id,
            "session_type": "desktop",
        },
        priority=90,
        timeout_seconds=1800,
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
    user: User = Depends(current_tenant_user),
    db: Session = Depends(get_db),
):
    _device, agent, view = _tenant_agent(body.agent_id, user, db)
    if not _is_supportable(view):
        raise HTTPException(status_code=403, detail="Device is not supportable under your current seat limit")
    service = RemoteAccessService(db)
    session = service.create_interactive_session(
        agent_id=agent.id,
        tenant_id=user.tenant_id,
        session_type="terminal",
        metadata=body.model_dump(exclude={"agent_id"}),
    )
    command = service.queue_operation(
        agent_id=agent.id,
        tenant_id=user.tenant_id,
        requested_by=user.id,
        operation="remote_terminal",
        payload={
            **body.model_dump(exclude={"agent_id"}),
            "session_id": session.session_id,
            "session_type": "terminal",
        },
        priority=80,
        timeout_seconds=1800,
    )
    service.attach_session_to_command(session.session_id, command.id)
    return {
        "session_id": session.session_id,
        "command_id": str(command.id),
        "session_type": "terminal",
        "stream_path": f"/api/v1/remote-access/sessions/{session.session_id}/dashboard",
        "status": session.status,
    }
