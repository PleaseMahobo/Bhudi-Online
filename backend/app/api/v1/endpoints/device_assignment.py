"""Tenant-scoped Device organization/site assignment.

Device is the authoritative managed endpoint. Agent ownership fields are
maintained only as a compatibility projection until legacy readers are removed.
"""
from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.dependencies import require_tenant_user
from app.database.session import get_db
from app.models.agent import Agent
from app.models.device import Device
from app.models.msp import Organization, Site
from app.models.user import User

router = APIRouter(prefix="/devices", tags=["devices"])


class DeviceAssignment(BaseModel):
    organization_id: uuid.UUID | None = None
    site_id: uuid.UUID | None = None


@router.patch("/{device_id}/assignment")
def assign_device(
    device_id: uuid.UUID,
    body: DeviceAssignment,
    db: Session = Depends(get_db),
    user: User = Depends(require_tenant_user),
):
    """Atomically assign a Device to an Organization and optional Site."""
    tenant_id = user.tenant_id
    if tenant_id is None:
        raise HTTPException(status_code=403, detail="Tenant association required")

    device = db.scalar(
        select(Device)
        .where(Device.id == device_id, Device.tenant_id == tenant_id)
        .with_for_update()
    )
    if device is None:
        # Do not reveal whether an out-of-tenant Device exists.
        raise HTTPException(status_code=404, detail="Device not found")

    fields = body.model_fields_set
    requested_org_id = body.organization_id if "organization_id" in fields else device.organization_id
    requested_site_id = body.site_id if "site_id" in fields else device.site_id

    # An explicit Organization change (including unassignment) without a
    # matching Site clears the previous Site before validation.
    if "organization_id" in fields and requested_org_id != device.organization_id and "site_id" not in fields:
        requested_site_id = None

    organization = None
    site = None

    if requested_site_id is not None:
        site = db.scalar(
            select(Site).where(
                Site.id == requested_site_id,
                Site.tenant_id == tenant_id,
                Site.enabled.is_(True),
            )
        )
        if site is None:
            raise HTTPException(status_code=404, detail="Site not found")
        if requested_org_id is None:
            requested_org_id = site.organization_id
        elif site.organization_id != requested_org_id:
            raise HTTPException(status_code=422, detail="Site does not belong to the selected organization")

    if requested_org_id is not None:
        organization = db.scalar(
            select(Organization).where(
                Organization.id == requested_org_id,
                Organization.tenant_id == tenant_id,
            )
        )
        if organization is None:
            raise HTTPException(status_code=404, detail="Organization not found")

    if requested_org_id is None and requested_site_id is not None:
        raise HTTPException(status_code=422, detail="A Site requires an Organization")

    if site is not None and (
        site.organization_id != requested_org_id or site.tenant_id != tenant_id
    ):
        raise HTTPException(status_code=422, detail="Invalid Organization/Site assignment")

    device.organization_id = requested_org_id
    device.site_id = requested_site_id

    # Temporary compatibility projection. Device remains authoritative.
    agent = db.scalar(
        select(Agent).where(Agent.device_id == device.id).with_for_update()
    )
    if agent is not None:
        if agent.tenant_id not in (None, device.tenant_id):
            raise HTTPException(status_code=409, detail="Device agent ownership mismatch")
        agent.tenant_id = device.tenant_id
        agent.organization_id = device.organization_id
        agent.site_id = device.site_id

    try:
        db.commit()
    except Exception:
        db.rollback()
        raise

    db.refresh(device)
    return {
        "id": str(device.id),
        "device_id": str(device.id),
        "agent_id": str(agent.id) if agent else None,
        "hostname": device.hostname,
        "tenant_id": str(device.tenant_id),
        "organization_id": str(device.organization_id) if device.organization_id else None,
        "organization_name": organization.name if organization else None,
        "site_id": str(device.site_id) if device.site_id else None,
        "site_name": site.name if site else None,
        "status": device.status,
    }
