"""Device metrics history API for dashboard charts."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from app.core.dependencies import current_tenant_user
from app.database.session import get_db
from app.models.device import Device
from app.models.agent import Agent
from app.services.device_access_service import DeviceAccessService

from app.services.metrics_service import get_metrics, latest_for_agents

router = APIRouter(prefix="/metrics", tags=["metrics"])


@router.get("/devices/{device_id}")
def device_metrics_history(
    device_id: str,
    minutes: int = Query(60, ge=5, le=10080),
    limit: int = Query(500, ge=10, le=5000),
    db: Session = Depends(get_db),
    user=Depends(current_tenant_user),
) -> dict[str, Any]:
    try:
        device_uuid = UUID(device_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Device not found")
    _device, agent = DeviceAccessService(db).get_agent_for_device(
        device_id=device_uuid, tenant_id=user.tenant_id
    )
    points = get_metrics(str(device_uuid), minutes=minutes, limit=limit)
    for point in points:
        point["device_id"] = str(device_uuid)
    latest = points[-1] if points else None
    return {
        "device_id": device_id,
        "minutes": minutes,
        "count": len(points),
        "latest": latest,
        "points": points,
    }


@router.get("/latest")
def metrics_latest(
    db: Session = Depends(get_db),
    user=Depends(current_tenant_user),
) -> dict[str, Any]:
    rows = (
        db.query(Device, Agent)
        .join(Agent, Agent.device_id == Device.id)
        .filter(Device.tenant_id == user.tenant_id, Agent.tenant_id == user.tenant_id)
        .all()
    )
    latest_by_device = latest_for_agents([str(device.id) for device, _agent in rows])
    latest = {
        str(device.id): latest_by_device[str(device.id)]
        for device, _agent in rows
        if str(device.id) in latest_by_device
    }
    return {"latest": latest}
