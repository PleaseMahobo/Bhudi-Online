"""Tenant-scoped canonical Device inventory and operations."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.core.dependencies import current_tenant_user
from app.database.session import get_db
from app.models.agent_command import AgentCommand
from app.models.device import Device
from app.models.user import User
from app.services.agent_dispatcher import AgentDispatcher
from app.services.device_access_service import DeviceAccessService

router = APIRouter()

ONLINE_SECS = 45
OVERDUE_SECS = 300


def _parse_seen(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
        except ValueError:
            return None
    return None


def _status_from_last_seen(last_seen: Any, explicit: str | None = None) -> str:
    seen = _parse_seen(last_seen)
    if seen is None:
        return (explicit or "unknown").lower()
    age = (datetime.now(timezone.utc) - seen).total_seconds()
    if age <= ONLINE_SECS:
        return "online"
    if age <= OVERDUE_SECS:
        return "offline"
    return "overdue"


def _device_payload(device: Device) -> dict[str, Any]:
    agent = device.agent
    last_seen = (agent.last_heartbeat or agent.last_seen) if agent is not None else device.last_seen
    status = _status_from_last_seen(last_seen, agent.status if agent is not None else device.status)
    health_score = agent.health_score if agent is not None else device.health_score
    grade = None
    if health_score is not None:
        grade = "A" if health_score >= 90 else "B" if health_score >= 80 else "C" if health_score >= 70 else "D" if health_score >= 60 else "F"

    return {
        "id": str(device.id),
        "device_id": str(device.id),
        "agent_id": str(agent.id) if agent is not None else None,
        "tenant_id": str(device.tenant_id) if device.tenant_id else None,
        "hostname": device.hostname or (agent.hostname if agent is not None else None) or "Unknown",
        "name": device.hostname,
        "status": status,
        "online": status == "online",
        "platform": agent.platform if agent is not None else None,
        "agent_version": (agent.agent_version if agent is not None else None) or device.agent_version,
        "ip_address": (agent.ip_address if agent is not None else None) or device.ip_address or device.ip,
        "cpu_percent": device.cpu,
        "memory_percent": device.ram,
        "disk_percent": device.disk,
        "health_score": health_score,
        "health_grade": grade,
        "last_seen": last_seen.isoformat() if last_seen is not None else None,
        "source": "canonical_device",
        "enabled": agent.enabled if agent is not None else None,
        "organization_id": str(device.organization_id) if device.organization_id else None,
        "organization_name": device.organization.name if device.organization is not None else None,
        "site_id": str(device.site_id) if device.site_id else None,
        "site_name": device.site.name if device.site is not None else None,
    }


def list_devices_unified(db: Session, tenant_ids: set[UUID]) -> dict[str, Any]:
    if not tenant_ids:
        return {
            "devices": [],
            "count": 0,
            "counts": {"online": 0, "offline": 0, "overdue": 0, "unknown": 0},
        }

    rows = db.scalars(
        select(Device)
        .options(
            joinedload(Device.agent),
            joinedload(Device.organization),
            joinedload(Device.site),
        )
        .where(Device.tenant_id.in_(tenant_ids))
        .order_by(Device.hostname.asc())
    ).unique().all()

    devices = [_device_payload(device) for device in rows]
    devices.sort(
        key=lambda item: (
            0 if item["status"] == "online" else 1,
            str(item.get("hostname") or "").lower(),
        )
    )
    counts = {"online": 0, "offline": 0, "overdue": 0, "unknown": 0}
    for device in devices:
        status = device.get("status") or "unknown"
        counts[status] = counts.get(status, 0) + 1
    return {"devices": devices, "count": len(devices), "counts": counts}


@router.get("/status")
def device_status(
    current_user: User = Depends(current_tenant_user),
    db: Session = Depends(get_db),
):
    tenant_ids = DeviceAccessService(db).authorized_tenant_ids(current_user)
    return list_devices_unified(db, tenant_ids)


@router.get("/")
def list_devices(
    db: Session = Depends(get_db),
    current_user: User = Depends(current_tenant_user),
):
    tenant_ids = DeviceAccessService(db).authorized_tenant_ids(current_user)
    return list_devices_unified(db, tenant_ids)


@router.get("/{device_id}")
def get_device(
    device_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(current_tenant_user),
):
    device = DeviceAccessService(db).get_device(current_user, device_id)
    db.refresh(device)
    return _device_payload(device)


@router.post("/{device_id}/inventory/{kind}")
def request_inventory(
    device_id: UUID,
    kind: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(current_tenant_user),
):
    kind = kind.lower().strip()
    if kind not in ("processes", "software"):
        raise HTTPException(status_code=400, detail="kind must be processes or software")

    access = DeviceAccessService(db)
    device = access.get_device(current_user, device_id)
    agent = access.get_agent_for_device(device)
    platform = (agent.platform or "").lower()

    if kind == "processes":
        command = "tasklist /fo csv /nh" if "win" in platform else "ps -eo pid,user,%cpu,%mem,comm --sort=-%cpu | head -80"
    elif "win" in platform:
        command = (
            "powershell -NoProfile -Command "
            '"Get-ItemProperty HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\* '
            ", HKLM:\\Software\\Wow6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\* "
            "| Select-Object DisplayName, DisplayVersion | Where-Object DisplayName | "
            'ConvertTo-Csv -NoTypeInformation"'
        )
    elif "darwin" in platform or "macos" in platform:
        command = "ls /Applications | head -100"
    else:
        command = "dpkg-query -W -f='\u0024{Package}\\t\u0024{Version}\\n' 2>/dev/null | head -100 || rpm -qa | head -100"

    queued = AgentDispatcher(db).queue_command(
        agent_id=agent.id,
        command_type="shell",
        payload={"command": command, "shell": True, "inventory_kind": kind, "device_id": str(device.id)},
        requested_by=current_user.id,
        priority=50,
        timeout_seconds=300,
    )
    return {
        "accepted": True,
        "device_id": str(device.id),
        "agent_id": str(agent.id),
        "command_id": str(queued.id),
        "kind": kind,
        "status": queued.status,
    }


@router.get("/{device_id}/commands/{command_id}")
def get_device_command(
    device_id: UUID,
    command_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(current_tenant_user),
):
    access = DeviceAccessService(db)
    device = access.get_device(current_user, device_id)
    agent = access.get_agent_for_device(device)
    command = db.scalar(
        select(AgentCommand).where(
            AgentCommand.id == command_id,
            AgentCommand.agent_id == agent.id,
        )
    )
    if command is None:
        raise HTTPException(status_code=404, detail="Command not found")
    return {
        "device_id": str(device.id),
        "agent_id": str(agent.id),
        "command_id": str(command.id),
        "status": command.status,
        "command_type": command.command_type,
        "payload": command.payload,
        "result": command.result,
        "stdout": command.stdout,
        "stderr": command.stderr,
        "exit_code": command.exit_code,
        "finished_at": command.completed_at.isoformat() if command.completed_at else None,
    }
