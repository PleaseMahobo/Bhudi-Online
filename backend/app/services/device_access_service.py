from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.agent import Agent
from app.models.device import Device
from app.models.msp import Technician
from app.models.user import User


class DeviceAccessService:
    """Canonical tenant-scoped access to managed Devices and their Agents.

    A user's own tenant is always an allowed scope. MSP cross-tenant access is
    granted only by an active Technician record containing the target tenant
    in assigned_tenant_ids. Client-supplied tenant IDs never grant access.
    """

    def __init__(self, db: Session):
        self.db = db

    def authorized_tenant_ids(self, user: User) -> set[UUID]:
        tenant_ids: set[UUID] = set()
        if user.tenant_id is not None:
            tenant_ids.add(user.tenant_id)

        technician = self.db.scalar(
            select(Technician).where(
                Technician.user_id == user.id,
                Technician.status == "active",
            )
        )
        if technician is not None:
            for raw_id in technician.assigned_tenant_ids or []:
                try:
                    tenant_ids.add(UUID(str(raw_id)))
                except (TypeError, ValueError, AttributeError):
                    continue
        return tenant_ids

    def get_device(
        self,
        user: User,
        device_id: UUID,
        *,
        for_update: bool = False,
    ) -> Device:
        tenant_ids = self.authorized_tenant_ids(user)
        if not tenant_ids:
            raise HTTPException(status_code=404, detail="Device not found")

        statement = select(Device).where(
            Device.id == device_id,
            Device.tenant_id.in_(tenant_ids),
        )
        if for_update:
            statement = statement.with_for_update()
        device = self.db.scalar(statement)
        if device is None:
            raise HTTPException(status_code=404, detail="Device not found")
        return device

    def get_agent_for_device(self, device: Device) -> Agent:
        agent = self.db.scalar(
            select(Agent).where(
                Agent.device_id == device.id,
                Agent.tenant_id == device.tenant_id,
            )
        )
        if agent is None:
            raise HTTPException(status_code=409, detail="Device has no enrolled Agent")
        if (
            not agent.enabled
            or agent.revoked
            or agent.quarantined
            or not agent.approved
            or not agent.trusted
            or agent.registration_state != "approved"
        ):
            raise HTTPException(status_code=409, detail="Device Agent is not authorized for operations")
        return agent

    def require_agent_access(self, user: User, agent_id: UUID) -> tuple[Device, Agent]:
        tenant_ids = self.authorized_tenant_ids(user)
        if not tenant_ids:
            raise HTTPException(status_code=404, detail="Device not found")

        agent = self.db.scalar(
            select(Agent).where(
                Agent.id == agent_id,
                Agent.tenant_id.in_(tenant_ids),
            )
        )
        if agent is None or agent.device_id is None:
            raise HTTPException(status_code=404, detail="Device not found")

        device = self.db.scalar(
            select(Device).where(
                Device.id == agent.device_id,
                Device.tenant_id == agent.tenant_id,
            )
        )
        if device is None:
            raise HTTPException(status_code=404, detail="Device not found")
        self.get_agent_for_device(device)
        return device, agent
