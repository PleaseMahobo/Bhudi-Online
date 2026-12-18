from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.access_tiers import require_mfa_for_actions
from app.core.dependencies import get_current_user
from app.database.session import get_db
from app.models.script import Script
from app.models.action import Action
from app.models.automation_log import AutomationLog
from app.models.incident import Incident
from app.models.response_action import ResponseAction
from app.models.agent_command import AgentCommand
from app.models.script_schedule import ScriptSchedule
from app.models.script_task import ScriptTask
from app.models.user import User
from app.services.agent_dispatcher import AgentDispatcher
from app.services.device_access_service import DeviceAccessService
from app.services.script_execution import ScriptExecutionError, validate_script_content, validate_shell

router = APIRouter(prefix="/scripts", tags=["Scripts"])


class ScriptCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    shell: str = "powershell"
    content: str = Field(min_length=1, max_length=100000)

    @field_validator("shell")
    @classmethod
    def shell_value(cls, value: str) -> str:
        try:
            return validate_shell(value)
        except ScriptExecutionError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("content")
    @classmethod
    def content_value(cls, value: str) -> str:
        try:
            return validate_script_content(value)
        except ScriptExecutionError as exc:
            raise ValueError(str(exc)) from exc


class ScriptUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    shell: str | None = None
    content: str | None = Field(default=None, max_length=100000)

    @field_validator("shell")
    @classmethod
    def shell_value(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return validate_shell(value)
        except ScriptExecutionError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("content")
    @classmethod
    def content_value(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return validate_script_content(value)
        except ScriptExecutionError as exc:
            raise ValueError(str(exc)) from exc


class BulkRunRequest(BaseModel):
    device_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)
    timeout_seconds: int = Field(default=300, ge=5, le=7200)
    max_retries: int = Field(default=1, ge=0, le=5)


class ScheduleCreate(BaseModel):
    device_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)
    run_at: datetime
    interval_seconds: int | None = Field(default=None, ge=60, le=31536000)
    max_retries: int = Field(default=1, ge=0, le=5)


def _tenant_id(user: User) -> uuid.UUID:
    if not user.tenant_id:
        raise HTTPException(status_code=403, detail="A tenant workspace is required")
    return user.tenant_id


def _authorized_tenants(db: Session, user: User) -> set[uuid.UUID]:
    tenants = DeviceAccessService(db).authorized_tenant_ids(user)
    if not tenants:
        raise HTTPException(status_code=403, detail="Tenant workspace access is required")
    return tenants


def _owned_script(db: Session, user: User, script_id: str) -> Script:
    script = db.scalar(select(Script).where(
        Script.id == script_id,
        Script.tenant_id.in_(_authorized_tenants(db, user)),
        Script.is_active.is_(True),
    ))
    if script is None:
        raise HTTPException(status_code=404, detail="Script not found")
    return script


def _script_dict(script: Script) -> dict[str, Any]:
    return {
        "id": script.id, "name": script.name, "description": script.description,
        "shell": script.shell, "content": script.content,
        "is_active": script.is_active, "tenant_id": str(script.tenant_id),
        "organization_id": str(script.organization_id) if script.organization_id else None,
        "site_id": str(script.site_id) if script.site_id else None,
        "created_at": script.created_at, "updated_at": script.updated_at,
    }


def _queue_for_device(
    db: Session, user: User, script: Script, device_id: uuid.UUID,
    *, timeout_seconds: int = 300, max_retries: int = 1,
) -> dict[str, Any]:
    access = DeviceAccessService(db)
    device = access.get_device(user, device_id)
    if device.tenant_id != script.tenant_id:
        raise HTTPException(status_code=404, detail="Script not found for this device tenant")
    agent = access.get_agent_for_device(device)
    incident = None
    if payload.incident_id is not None:
        incident = db.scalar(select(Incident).where(
            Incident.id == str(payload.incident_id),
            Incident.device_id == str(device.id),
            Incident.tenant_id == str(device.tenant_id),
        ))
        if incident is None:
            raise HTTPException(status_code=404, detail="Incident not found for this device")

    dispatcher = AgentDispatcher(db)
    try:
        command = dispatcher.queue_command(
            agent_id=agent.id,
            command_type="remote_script",
            payload={
                "script": script.content, "interpreter": script.shell,
                "timeout_seconds": timeout_seconds, "script_name": script.name,
            },
            requested_by=user.id, priority=90, timeout_seconds=timeout_seconds,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    task = ScriptTask(
        script_id=script.id, device_id=device.id, tenant_id=device.tenant_id,
        status="queued", parameters={"script_name": script.name, "interpreter": script.shell},
        agent_command_id=command.id, requested_by=user.id, attempt_count=1,
        max_retries=max_retries, idempotency_key=str(uuid.uuid4()),
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    return {"task_id": str(task.id), "command_id": str(command.id),
            "device_id": str(device.id), "agent_id": str(agent.id), "status": task.status}


@router.get("")
def list_scripts(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = db.scalars(select(Script).where(
        Script.tenant_id.in_(_authorized_tenants(db, user)), Script.is_active.is_(True)
    ).order_by(Script.updated_at.desc())).all()
    return {"scripts": [_script_dict(row) for row in rows], "count": len(rows)}


@router.post("", status_code=status.HTTP_201_CREATED)
def create_script(payload: ScriptCreate, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    tenant_id = _tenant_id(user)
    script = Script(
        tenant_id=tenant_id, name=payload.name.strip(), description=payload.description,
        shell=payload.shell, content=payload.content, created_by=user.id, is_active=True,
    )
    db.add(script)
    db.commit()
    db.refresh(script)
    return _script_dict(script)


@router.get("/{script_id}")
def get_script(script_id: str, db: Session = Depends(get_db),
               user: User = Depends(get_current_user)):
    return _script_dict(_owned_script(db, user, script_id))


@router.patch("/{script_id}")
def update_script(script_id: str, payload: ScriptUpdate, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    script = _owned_script(db, user, script_id)
    changes = payload.model_dump(exclude_unset=True)
    if "name" in changes and changes["name"] is not None:
        changes["name"] = changes["name"].strip()
    for key, value in changes.items():
        setattr(script, key, value)
    db.add(script)
    db.commit()
    db.refresh(script)
    return _script_dict(script)


@router.delete("/{script_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_script(script_id: str, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    # Soft-delete preserves run history and prevents old task FKs from cascading.
    script = _owned_script(db, user, script_id)
    script.is_active = False
    db.add(script)
    db.commit()
    return None


@router.post("/{script_id}/run")
def run_script(script_id: str, payload: BulkRunRequest,
               db: Session = Depends(get_db),
               user: User = Depends(require_mfa_for_actions)):
    script = _owned_script(db, user, script_id)
    results = []
    for device_id in payload.device_ids:
        results.append(_queue_for_device(
            db, user, script, device_id,
            timeout_seconds=payload.timeout_seconds, max_retries=payload.max_retries,
        ))
    return {"script_id": script.id, "queued": len(results), "results": results}


@router.post("/{script_id}/schedules", status_code=status.HTTP_201_CREATED)
def create_schedule(script_id: str, payload: ScheduleCreate,
                    db: Session = Depends(get_db),
                    user: User = Depends(require_mfa_for_actions)):
    script = _owned_script(db, user, script_id)
    access = DeviceAccessService(db)
    device_rows = [access.get_device(user, device_id) for device_id in payload.device_ids]
    if any(device.tenant_id != script.tenant_id for device in device_rows):
        raise HTTPException(status_code=404, detail="Script not found for one or more target devices")
    now = datetime.now(timezone.utc)
    run_at = payload.run_at
    if run_at.tzinfo is None:
        raise HTTPException(status_code=422, detail="run_at must include a timezone")
    if run_at <= now:
        raise HTTPException(status_code=422, detail="run_at must be in the future")
    schedule = ScriptSchedule(
        tenant_id=script.tenant_id, script_id=script.id, created_by=user.id,
        organization_id=script.organization_id, site_id=script.site_id,
        target_device_ids=[str(device.id) for device in device_rows],
        run_at=run_at, next_run_at=run_at, interval_seconds=payload.interval_seconds,
        max_retries=payload.max_retries,
    )
    db.add(schedule)
    db.commit()
    db.refresh(schedule)
    return {"id": str(schedule.id), "script_id": script.id,
            "target_count": len(device_rows), "next_run_at": schedule.next_run_at,
            "interval_seconds": schedule.interval_seconds, "enabled": schedule.enabled}


@router.get("/schedules/list")
def list_schedules(db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    rows = db.scalars(select(ScriptSchedule).where(
        ScriptSchedule.tenant_id.in_(_authorized_tenants(db, user))
    ).order_by(ScriptSchedule.next_run_at.asc())).all()
    return {"schedules": [{
        "id": str(row.id), "script_id": row.script_id,
        "target_device_ids": row.target_device_ids, "next_run_at": row.next_run_at,
        "last_run_at": row.last_run_at, "interval_seconds": row.interval_seconds,
        "max_retries": row.max_retries, "enabled": row.enabled,
    } for row in rows]}


@router.patch("/schedules/{schedule_id}")
def set_schedule(schedule_id: uuid.UUID, enabled: bool,
                 db: Session = Depends(get_db),
                 user: User = Depends(require_mfa_for_actions)):
    row = db.scalar(select(ScriptSchedule).where(
        ScriptSchedule.id == schedule_id, ScriptSchedule.tenant_id == _tenant_id(user)
    ))
    if row is None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    row.enabled = enabled
    db.add(row)
    db.commit()
    return {"id": str(row.id), "enabled": row.enabled}


@router.delete("/schedules/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_schedule(schedule_id: uuid.UUID, db: Session = Depends(get_db),
                    user: User = Depends(require_mfa_for_actions)):
    row = db.scalar(select(ScriptSchedule).where(
        ScriptSchedule.id == schedule_id,
        ScriptSchedule.tenant_id == _tenant_id(user),
    ))
    if row is None:
        raise HTTPException(status_code=404, detail="Schedule not found")
    db.delete(row)
    db.commit()
    return None


@router.get("/agents/{agent_id}/commands")
def script_command_history(agent_id: uuid.UUID, db: Session = Depends(get_db),
                           user: User = Depends(get_current_user)):
    DeviceAccessService(db).require_agent_access(user, agent_id)
    rows = db.scalars(select(AgentCommand).where(
        AgentCommand.agent_id == agent_id,
        AgentCommand.command_type == "remote_script",
    ).order_by(AgentCommand.queued_at.desc()).limit(100)).all()
    tasks = db.scalars(select(ScriptTask).where(
        ScriptTask.agent_command_id.in_([row.id for row in rows])
    )).all() if rows else []
    task_by_command = {str(task.agent_command_id): task for task in tasks}
    return {"commands": [{
        "id": str(row.id), "command_id": str(row.id), "agent_id": str(row.agent_id),
        "command_type": row.command_type, "status": row.status,
        "queued_at": row.queued_at.isoformat() if row.queued_at else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        "stdout": row.stdout, "stderr": row.stderr, "exit_code": row.exit_code,
        "task_id": str(task_by_command[str(row.id)].id) if str(row.id) in task_by_command else None,
    } for row in rows]}


@router.get("/agents/{agent_id}/commands/{command_id}")
def script_command_result(agent_id: uuid.UUID, command_id: uuid.UUID,
                          db: Session = Depends(get_db),
                          user: User = Depends(get_current_user)):
    DeviceAccessService(db).require_agent_access(user, agent_id)
    row = db.scalar(select(AgentCommand).where(
        AgentCommand.id == command_id, AgentCommand.agent_id == agent_id,
        AgentCommand.command_type == "remote_script",
    ))
    if row is None:
        raise HTTPException(status_code=404, detail="Script command not found")
    task = db.scalar(select(ScriptTask).where(ScriptTask.agent_command_id == row.id))
    return {
        "id": str(row.id), "command_id": str(row.id), "agent_id": str(row.agent_id),
        "command_type": row.command_type, "status": row.status,
        "queued_at": row.queued_at.isoformat() if row.queued_at else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        "stdout": row.stdout, "stderr": row.stderr, "exit_code": row.exit_code,
        "task_id": str(task.id) if task else None,
    }


@router.get("/tasks/{task_id}")
def get_script_task(task_id: str, db: Session = Depends(get_db),
                    user: User = Depends(get_current_user)):
    task = db.scalar(select(ScriptTask).where(
        ScriptTask.id == task_id, ScriptTask.tenant_id.in_(_authorized_tenants(db, user))
    ))
    if task is None:
        raise HTTPException(status_code=404, detail="Script task not found")
    return {"id": str(task.id), "script_id": str(task.script_id),
            "device_id": str(task.device_id), "status": task.status,
            "agent_command_id": str(task.agent_command_id) if task.agent_command_id else None,
            "attempt_count": task.attempt_count, "max_retries": task.max_retries,
            "exit_code": task.exit_code, "stdout": task.output,
            "stderr": task.error_output, "created_at": task.created_at,
            "started_at": task.started_at, "completed_at": task.completed_at}


# Backward-compatible automation endpoint. This replaces the legacy route that
# fabricated tenant_id from device_id and only wrote an Action without dispatch.
class AutomationRunRequest(BaseModel):
    device_id: uuid.UUID
    script_name: str = Field(min_length=1, max_length=255)
    shell: str = "powershell"
    content: str = Field(min_length=1, max_length=100000)
    parameters: dict[str, Any] | None = None
    incident_id: uuid.UUID | None = None
    response_action: str | None = None

    @field_validator("shell")
    @classmethod
    def automation_shell(cls, value: str) -> str:
        try:
            return validate_shell(value)
        except ScriptExecutionError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("content")
    @classmethod
    def automation_content(cls, value: str) -> str:
        try:
            return validate_script_content(value)
        except ScriptExecutionError as exc:
            raise ValueError(str(exc)) from exc


automation_router = APIRouter(prefix="/automation", tags=["automation"])


@automation_router.post("/run")
def run_automation_compat(
    payload: AutomationRunRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_mfa_for_actions),
):
    access = DeviceAccessService(db)
    device = access.get_device(user, payload.device_id)
    agent = access.get_agent_for_device(device)
    incident = None
    if payload.incident_id is not None:
        incident = db.scalar(select(Incident).where(
            Incident.id == str(payload.incident_id),
            Incident.device_id == str(device.id),
            Incident.tenant_id == str(device.tenant_id),
        ))
        if incident is None:
            raise HTTPException(status_code=404, detail="Incident not found for this device")
    script = Script(
        tenant_id=device.tenant_id,
        organization_id=device.organization_id,
        site_id=device.site_id,
        created_by=user.id,
        name=payload.script_name.strip(),
        description="Ad-hoc automation execution",
        is_active=True,
        shell=payload.shell,
        content=payload.content,
    )
    db.add(script)
    db.flush()
    dispatcher = AgentDispatcher(db)
    try:
        command = dispatcher.queue_command(
            agent_id=agent.id,
            command_type="remote_script",
            payload={
                "script": payload.content,
                "interpreter": payload.shell,
                "timeout_seconds": 300,
                "script_name": payload.script_name.strip(),
                "parameters": payload.parameters or {},
            },
            requested_by=user.id,
            priority=90,
            timeout_seconds=300,
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    task = ScriptTask(
        script_id=script.id,
        device_id=device.id,
        tenant_id=device.tenant_id,
        status="queued",
        parameters={
            **(payload.parameters or {}),
            "incident_id": str(payload.incident_id) if payload.incident_id else None,
            "response_action": payload.response_action,
            "interpreter": payload.shell,
        },
        agent_command_id=command.id,
        requested_by=user.id,
        attempt_count=1,
        max_retries=1,
        idempotency_key=str(uuid.uuid4()),
    )
    db.add(task)
    db.flush()
    action = Action(
        device_id=str(device.id), tenant_id=str(device.tenant_id),
        type="automation.run",
        payload={"script_id": str(script.id), "task_id": str(task.id), "command_id": str(command.id)},
        status="queued", result="queued",
    )
    db.add(action)
    response_action = None
    if incident is not None:
        response_action = ResponseAction(
            incident_id=str(incident.id), device_id=str(device.id),
            tenant_id=str(device.tenant_id),
            action=payload.response_action or "automation.run",
            status="queued", initiated_by=str(user.id),
        )
        db.add(response_action)
    db.add(AutomationLog(
        incident_id=str(incident.id) if incident is not None else None,
        action="automation.run", result="queued",
    ))
    db.commit()
    db.refresh(task)
    data = {
        "script_id": script.id, "task_id": str(task.id),
        "command_id": str(command.id), "device_id": str(device.id),
        "agent_id": str(agent.id), "action_id": str(action.id),
    }
    if response_action is not None:
        db.refresh(response_action)
        data["response_action_id"] = str(response_action.id)
    return {
        "status": "queued",
        "message": "Automation dispatched to the authorized endpoint command queue",
        "data": data,
    }
