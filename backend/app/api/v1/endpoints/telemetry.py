"""Telemetry routes — aliases onto metrics service."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from app.core.dependencies import current_tenant_user
from app.database.session import get_db
from app.services.device_access_service import DeviceAccessService
from uuid import UUID

from app.services.metrics_service import get_metrics

router = APIRouter(prefix="/telemetry", tags=["telemetry"])


@router.get("/devices/{device_id}")
def telemetry_device(
    device_id: str,
    minutes: int = Query(60, ge=5, le=10080),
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
    points = get_metrics(str(device_uuid), minutes=minutes)
    for point in points:
        point["device_id"] = str(device_uuid)
    return {"device_id": str(device_uuid), "count": len(points), "points": points}
