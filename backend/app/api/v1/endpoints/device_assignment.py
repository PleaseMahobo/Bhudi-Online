"""Tenant-safe canonical Device organization/site assignment."""
from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.dependencies import require_tenant_user
from app.database.session import get_db
from app.models.agent import Agent
from app.models.msp import Organization, Site
from app.models.user import User
from app.services.device_access_service import DeviceAccessService

router = APIRouter(prefix="/devices", tags=["devices"])


class DeviceAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    organization_id: UUID | None = None
    site_id: UUID | None = None


@router.patch("/{device_id}/assignment")
def assign_device(
    device_id: UUID,
    body: DeviceAssignment,
    db: Session = Depends(get_db),
    user: User = Depends(require_tenant_user),
):
    """Atomically assign a canonical Device; Agent ownership is only mirrored for compatibility."""
    if not body.model_fields_set:
        raise HTTPException(status_code=400, detail="Provide organization_id or site_id")

    access = DeviceAccessService(db)
    device = access.get_device(user, device_id, for_update=True)
    tenant_id = device.tenant_id
    if tenant_id is None:
        raise HTTPException(status_code=409, detail="Device has no tenant owner")

    try:
        old_organization_id = device.organization_id
        if "organization_id" in body.model_fields_set:
            organization = None
            if body.organization_id is not None:
                organization = db.scalar(
                    select(Organization).where(
                        Organization.id == body.organization_id,
                        Organization.tenant_id == tenant_id,
                    )
                )
                if organization is None:
                    raise HTTPException(status_code=404, detail="Organization not found")
            device.organization_id = organization.id if organization else None

            # An organization change must not retain a Site from the old org.
            if body.organization_id != old_organization_id and "site_id" not in body.model_fields_set:
                device.site_id = None
            if organization is None and "site_id" not in body.model_fields_set:
                device.site_id = None

        if "site_id" in body.model_fields_set:
            if body.site_id is None:
                device.site_id = None
            else:
                site = db.scalar(
                    select(Site).where(
                        Site.id == body.site_id,
                        Site.tenant_id == tenant_id,
                    )
                )
                if site is None:
                    raise HTTPException(status_code=404, detail="Site not found")
                if device.organization_id is not None and site.organization_id != device.organization_id:
                    raise HTTPException(status_code=409, detail="Site does not belong to the selected Organization")
                if device.organization_id is None:
                    organization = db.scalar(
                        select(Organization).where(
                            Organization.id == site.organization_id,
                            Organization.tenant_id == tenant_id,
                        )
                    )
                    if organization is None:
                        raise HTTPException(status_code=409, detail="Site Organization is invalid")
                    device.organization_id = organization.id
                device.site_id = site.id

        if device.site_id is not None and device.organization_id is None:
            raise HTTPException(status_code=409, detail="A Site requires an Organization")

        # Compatibility projection only. Device remains the ownership source.
        agent = db.scalar(
            select(Agent).where(
                Agent.device_id == device.id,
                Agent.tenant_id == tenant_id,
            )
        )
        if agent is not None:
            agent.organization_id = device.organization_id
            agent.site_id = device.site_id

        db.add(device)
        if agent is not None:
            db.add(agent)
        db.commit()
        db.refresh(device)
        if agent is not None:
            db.refresh(agent)
    except Exception:
        db.rollback()
        raise

    return {
        "id": str(device.id),
        "device_id": str(device.id),
        "agent_id": str(agent.id) if agent else None,
        "hostname": device.hostname,
        "tenant_id": str(device.tenant_id),
        "organization_id": str(device.organization_id) if device.organization_id else None,
        "site_id": str(device.site_id) if device.site_id else None,
        "status": device.status,
    }
