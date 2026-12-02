from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database.session import get_db
from app.core.dependencies import current_tenant_user
from app.services.device_access_service import DeviceAccessService
from app.schemas.device_management import PatchRingResponse, PatchRolloutResponse
from app.services.device_management_service import DeviceManagementService

router = APIRouter()


class PatchScanRequest(BaseModel):
    platform: str
    packages: list[str] | None = None


class PatchRingRequest(BaseModel):
    name: str
    tier: str


class PatchRolloutRequest(BaseModel):
    name: str
    ring_id: str
    device_ids: list[str]


class PatchRolloutExecuteRequest(BaseModel):
    """Optional body for POST /rollouts/{id}/execute."""

    action: str = Field(
        default="install",
        description="scan | install | scan_and_install",
    )
    payload: dict[str, Any] | None = Field(
        default=None,
        description="Forwarded to agent (e.g. kb, max_updates)",
    )


def _service(db: Session = Depends(get_db)) -> DeviceManagementService:
    return DeviceManagementService(db)


@router.post("/scan")
def scan_for_updates(payload: PatchScanRequest, user=Depends(current_tenant_user)) -> dict[str, Any]:
    """
    Legacy stub endpoint (package list only).
    Prefer rollout execute with action=scan so agents run real Windows Update COM scans.
    """
    packages = payload.packages or []
    updates = [
        {"name": package, "version": "unknown", "severity": "unspecified", "note": "use agent patch_scan for live data"}
        for package in packages
    ]
    return {
        "platform": payload.platform,
        "packages": packages,
        "updates": updates,
        "hint": "Queue patch_scan on agents via POST /rollouts/{id}/execute with action=scan",
    }


@router.post("/rings", response_model=PatchRingResponse)
def create_ring(
    payload: PatchRingRequest,
    service: DeviceManagementService = Depends(_service),
    user=Depends(current_tenant_user),
) -> PatchRingResponse:
    ring = service.create_patch_ring(name=payload.name, tier=payload.tier)
    return PatchRingResponse(id=ring.id, name=ring.name, tier=ring.tier)


@router.post("/rollouts", response_model=PatchRolloutResponse)
def create_rollout(
    payload: PatchRolloutRequest,
    service: DeviceManagementService = Depends(_service),
    user=Depends(current_tenant_user),
) -> PatchRolloutResponse:
    authorized_tenant_ids = DeviceAccessService(service.db).authorized_tenant_ids(user)
    try:
        rollout = service.create_rollout(
            name=payload.name,
            ring_id=UUID(payload.ring_id),
            device_ids=payload.device_ids,
            authorized_tenant_ids=authorized_tenant_ids,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return PatchRolloutResponse(
        id=rollout.id,
        name=rollout.name,
        ring_id=rollout.ring_id,
        ring_name=rollout.ring.name if rollout.ring is not None else None,
        device_ids=rollout.device_ids,
        status=rollout.status,
    )


@router.post("/rollouts/{rollout_id}/execute")
def execute_rollout(
    rollout_id: str,
    body: PatchRolloutExecuteRequest | None = None,
    service: DeviceManagementService = Depends(_service),
    user=Depends(current_tenant_user),
) -> dict[str, Any]:
    """
    Queue patch_scan and/or patch_install on each device in the rollout.

    device_ids must be canonical Device UUIDs owned by one authorized tenant.
    The control plane resolves the current trusted Agent attached to each Device.
    """
    opts = body or PatchRolloutExecuteRequest()
    try:
        rollout, dispatch = service.execute_rollout(
            UUID(rollout_id),
            action=opts.action,
            payload=opts.payload,
            requested_by=user.id,
            authorized_tenant_ids=DeviceAccessService(service.db).authorized_tenant_ids(user),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if rollout is None:
        raise HTTPException(status_code=404, detail="rollout_not_found")

    return {
        "id": str(rollout.id),
        "name": rollout.name,
        "ring_id": str(rollout.ring_id),
        "ring_name": rollout.ring.name if rollout.ring is not None else None,
        "device_ids": rollout.device_ids,
        "status": rollout.status,
        "dispatch": dispatch,
    }


@router.post("/rollouts/{rollout_id}/rollback", response_model=PatchRolloutResponse)
def rollback_rollout(
    rollout_id: str,
    service: DeviceManagementService = Depends(_service),
    user=Depends(current_tenant_user),
) -> PatchRolloutResponse:
    try:
        rollout = service.rollback_rollout(
            UUID(rollout_id),
            authorized_tenant_ids=DeviceAccessService(service.db).authorized_tenant_ids(user),
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="rollout_not_found") from exc
    if rollout is None:
        raise HTTPException(status_code=404, detail="rollout_not_found")
    return PatchRolloutResponse(
        id=rollout.id,
        name=rollout.name,
        ring_id=rollout.ring_id,
        ring_name=rollout.ring.name if rollout.ring is not None else None,
        device_ids=rollout.device_ids,
        status=rollout.status,
    )


@router.get("/compliance")
def compliance_report(
    service: DeviceManagementService = Depends(_service),
    user=Depends(current_tenant_user),
) -> dict[str, Any]:
    return service.compliance_summary(
        DeviceAccessService(service.db).authorized_tenant_ids(user)
    )
