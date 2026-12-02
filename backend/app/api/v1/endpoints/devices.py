"""Tenant-scoped device listing + status for dashboard (DB agents + runtime)."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.dependencies import get_current_user
from app.database.session import get_db
from app.models.agent import Agent
from app.models.agent_command import AgentCommand
from app.models.device import Device
from app.models.user import User
from app.state import device_state
from app.services import device_service
from app.services.agent_dispatcher import AgentDispatcher
from app.services.device_access_service import DeviceAccessService

router = APIRouter()

ONLINE_SECS = 45
OVERDUE_SECS = 300


def _parse_seen(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except Exception:
            return None
    return None


def _status_from_last_seen(last_seen: Any, explicit: str | None = None) -> str:
    seen = _parse_seen(last_seen)
    if seen is None:
        return (explicit or "unknown").lower()
    now = datetime.now(timezone.utc)
    age = (now - seen).total_seconds()
    if age <= ONLINE_SECS:
        return "online"
    if age <= OVERDUE_SECS:
        return "offline"
    return "overdue"


def _normalize_row(raw: dict[str, Any]) -> dict[str, Any]:
    device_id = str(raw.get("device_id") or raw.get("id") or "")
    agent_id = str(raw.get("agent_id") or "")
    last_seen = raw.get("last_seen")
    if hasattr(last_seen, "isoformat"):
        last_seen_s = last_seen.isoformat()
    else:
        last_seen_s = last_seen
    status = _status_from_last_seen(last_seen, raw.get("status"))
    health_score = raw.get("health_score")
    try:
        health_score = int(health_score) if health_score is not None else None
    except Exception:
        health_score = None
    grade = raw.get("health_grade")
    if grade is None and health_score is not None:
        if health_score >= 90:
            grade = "A"
        elif health_score >= 80:
            grade = "B"
        elif health_score >= 70:
            grade = "C"
        elif health_score >= 60:
            grade = "D"
        else:
            grade = "F"
    return {
        "id": device_id or agent_id,
        "device_id": device_id or agent_id,
        "agent_id": agent_id or None,
        "hostname": raw.get("hostname") or raw.get("name") or agent_id or "Unknown",
        "name": raw.get("name") or raw.get("hostname"),
        "status": status,
        "online": status == "online",
        "platform": raw.get("platform"),
        "agent_version": raw.get("agent_version") or raw.get("version"),
        "ip_address": raw.get("ip_address") or raw.get("ip"),
        "cpu_percent": raw.get("cpu_percent"),
        "memory_percent": raw.get("memory_percent"),
        "disk_percent": raw.get("disk_percent"),
        "temperature_c": raw.get("temperature_c"),
        "smart_status": raw.get("smart_status"),
        "health_score": health_score,
        "health_grade": grade,
        "consecutive_misses": raw.get("consecutive_misses"),
        "last_seen": last_seen_s,
        "source": raw.get("source") or "unknown",
        "enabled": raw.get("enabled"),
        "organization_id": str(raw["organization_id"]) if raw.get("organization_id") else None,
        "organization_name": raw.get("organization_name"),
        "site_id": str(raw["site_id"]) if raw.get("site_id") else None,
        "site_name": raw.get("site_name"),
    }


def _merge_row(by_id: dict[str, dict[str, Any]], row: dict[str, Any]) -> None:
    rid = row.get("id") or ""
    if not rid:
        return
    if rid not in by_id:
        by_id[rid] = row
        return
    for k, v in row.items():
        if by_id[rid].get(k) in (None, "", "unknown") and v not in (None, ""):
            by_id[rid][k] = v
    by_id[rid]["status"] = _status_from_last_seen(
        by_id[rid].get("last_seen"), by_id[rid].get("status")
    )
    by_id[rid]["online"] = by_id[rid]["status"] == "online"


def _runtime_agents(tenant_id: UUID, db: Session) -> list[dict[str, Any]]:
    """Merge volatile heartbeat telemetry onto persistent Device identities."""
    try:
        from app.api.v1.endpoints import agent_runtime
        out = []
        for runtime in (getattr(agent_runtime, "_agents", {}) or {}).values():
            try:
                agent = db.get(Agent, UUID(str(runtime.get("agent_id"))))
            except (ValueError, TypeError):
                continue
            if agent is None or agent.device_id is None:
                continue
            device = db.get(Device, agent.device_id)
            if device is None or device.tenant_id != tenant_id or agent.tenant_id != tenant_id:
                continue
            row = {
                **runtime,
                "id": str(device.id),
                "device_id": str(device.id),
                "agent_id": str(agent.id),
                "hostname": device.hostname or agent.hostname,
                "organization_id": str(device.organization_id) if device.organization_id else None,
                "site_id": str(device.site_id) if device.site_id else None,
                "last_seen": runtime.get("last_seen") or agent.last_seen,
                "status": runtime.get("status") or agent.status,
                "source": "runtime",
            }
            out.append(_normalize_row(row))
        return out
    except Exception as exc:
        print(f"[devices] runtime agents unavailable: {exc}")
        return []


def _sql_agents(db: Session, tenant_id: UUID) -> list[dict[str, Any]]:
    """Persistent Device -> Agent rows; Device is the returned inventory identity."""
    try:
        rows = (
            db.query(Device, Agent)
            .join(Agent, Agent.device_id == Device.id)
            .filter(Device.tenant_id == tenant_id, Agent.tenant_id == tenant_id)
            .filter(Agent.revoked.is_(False))
            .order_by(Agent.last_seen.desc().nullslast())
            .all()
        )
    except Exception as exp:
        print(f"[devices] SQL Device/Agent list failed: {exp}")
        return []

    out: list[dict[str, Any]] = []
    for device, agent in rows:
        out.append(_normalize_row({
            "id": str(device.id),
            "device_id": str(device.id),
            "agent_id": str(agent.id),
            "hostname": device.hostname or agent.hostname,
            "status": agent.status or device.status,
            "platform": agent.platform,
            "agent_version": agent.agent_version or device.agent_version,
            "ip_address": device.ip_address or agent.ip_address,
            "last_seen": agent.last_seen or device.last_seen,
            "enabled": agent.enabled,
            "health_score": device.health_score or agent.health_score,
            "organization_id": device.organization_id,
            "site_id": device.site_id,
            "source": "device_agent_db",
        }))
    return out

@router.get("/status")
def device_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return list_devices_unified(db, current_user.tenant_id)


@router.get("/")
def list_devices(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.tenant_id is None:
        raise HTTPException(status_code=403, detail="Tenant context required")
    return list_devices_unified(db, current_user.tenant_id)


def list_devices_unified(
    db: Session | None = None,
    tenant_id: UUID | None = None,
) -> dict[str, Any]:
    if tenant_id is None:
        return {"devices": [], "count": 0, "counts": {"online": 0, "offline": 0, "overdue": 0, "unknown": 0}}

    by_id: dict[str, dict[str, Any]] = {}

    if db is not None:
        for row in _sql_agents(db, tenant_id):
            _merge_row(by_id, row)

    for row in _runtime_agents(tenant_id, db) if db is not None else []:
        _merge_row(by_id, row)

    try:
        for d in device_state.get_devices():
            raw_tenant = d.get("tenant_id")
            if not raw_tenant or str(raw_tenant) != str(tenant_id):
                continue
            row = _normalize_row({**d, "source": d.get("source") or "memory"})
            _merge_row(by_id, row)
    except Exception as exc:
        print(f"[devices] memory list failed: {exc}")

    if db is not None:
        try:
            rows = device_service.get_devices(db, tenant_id=tenant_id)
            for d in rows:
                rid = str(getattr(d, "id", "") or "")
                row = _normalize_row(
                    {
                        "id": rid,
                        "device_id": rid,
                        "hostname": getattr(d, "hostname", None),
                        "status": getattr(d, "status", None),
                        "ip": getattr(d, "ip", None),
                        "last_seen": getattr(d, "last_seen", None),
                        "cpu_percent": getattr(d, "cpu", None),
                        "memory_percent": getattr(d, "ram", None),
                        "disk_percent": getattr(d, "disk", None),
                        "health_score": getattr(d, "health_score", None),
                        "consecutive_misses": getattr(d, "consecutive_misses", None),
                        "source": "db",
                        "organization_id": getattr(d, "organization_id", None),
                        "site_id": getattr(d, "site_id", None),
                    }
                )
                _merge_row(by_id, row)
        except Exception as exp:
            print(f"[devices] DB Device list failed: {exp}")

    devices = sorted(
        by_id.values(),
        key=lambda r: (0 if r.get("status") == "online" else 1, str(r.get("hostname") or "").lower()),
    )
    counts = {"online": 0, "offline": 0, "overdue": 0, "unknown": 0}
    for d in devices:
        s = d.get("status") or "unknown"
        counts[s] = counts.get(s, 0) + 1

    return {"devices": devices, "count": len(devices), "counts": counts}


def _find_agent(device_id: str, tenant_id: UUID, db: Session) -> tuple[Device, Agent]:
    try:
        device_uuid = UUID(device_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Device not found")
    return DeviceAccessService(db).get_agent_for_device(
        device_id=device_uuid,
        tenant_id=tenant_id,
    )


@router.get("/{device_id}")
def get_device(
    device_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.tenant_id is None:
        raise HTTPException(status_code=403, detail="Tenant context required")
    unified = list_devices_unified(db, current_user.tenant_id)
    for d in unified["devices"]:
        if d.get("id") == device_id or d.get("hostname") == device_id:
            return d
    raise HTTPException(status_code=404, detail="Device not found")


@router.post("/{device_id}/inventory/{kind}")
def request_inventory(
    device_id: str,
    kind: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if current_user.tenant_id is None:
        raise HTTPException(status_code=403, detail="Tenant context required")
    kind = kind.lower().strip()
    if kind not in ("processes", "software"):
        raise HTTPException(400, "kind must be processes or software")

    device, agent = _find_agent(device_id, current_user.tenant_id, db)
    agent_id = str(agent.id)
    platform = str(agent.platform or "").lower()

    if kind == "processes":
        if "win" in platform:
            cmd = "tasklist /fo csv /nh"
        else:
            cmd = "ps -eo pid,user,%cpu,%mem,comm --sort=-%cpu | head -80"
    else:
        if "win" in platform:
            cmd = (
                "powershell -NoProfile -Command "
                '"Get-ItemProperty HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\* '
                ", HKLM:\\Software\\Wow6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\* "
                "| Select-Object DisplayName, DisplayVersion | Where-Object DisplayName | "
                'ConvertTo-Csv -NoTypeInformation"'
            )
        elif "darwin" in platform or "macos" in platform:
            cmd = "ls /Applications | head -100"
        else:
            cmd = "dpkg-query -W -f='${Package}\\t${Version}\\n' 2>/dev/null | head -100 || rpm -qa | head -100"

    command = AgentDispatcher(db).queue_command(
        agent_id=agent.id,
        tenant_id=current_user.tenant_id,
        requested_by=current_user.id,
        command_type="shell",
        payload={"command": cmd, "shell": True, "inventory_kind": kind, "device_id": str(device.id)},
        priority=50,
    )
    return {
        "accepted": True,
        "command_id": str(command.id),
        "kind": kind,
        "command": cmd,
        "agent_id": str(agent.id),
        "device_id": str(device.id),
    }



@router.get("/{device_id}/commands/{command_id}")
def get_device_command(
    device_id: str,
    command_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if current_user.tenant_id is None:
        raise HTTPException(status_code=403, detail="Tenant context required")
    device, agent = _find_agent(device_id, current_user.tenant_id, db)
    try:
        command_uuid = UUID(command_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Command not found")
    command = (
        db.query(AgentCommand)
        .filter(AgentCommand.id == command_uuid, AgentCommand.agent_id == agent.id)
        .one_or_none()
    )
    if command is None:
        raise HTTPException(status_code=404, detail="Command not found")
    return {
        "command_id": str(command.id),
        "device_id": str(device.id),
        "agent_id": str(agent.id),
        "status": command.status,
        "command": (command.payload or {}).get("command") if isinstance(command.payload, dict) else None,
        "result": {
            "exit_code": command.exit_code,
            "stdout": command.stdout,
            "stderr": command.stderr,
        },
        "finished_at": command.completed_at.isoformat() if command.completed_at else None,
    }
