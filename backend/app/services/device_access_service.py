"""Canonical tenant-scoped access to managed Devices and their Agents."""
from __future__ import annotations

import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.agent import Agent
from app.models.device import Device


class DeviceAccessService:
    """Resolve resources through Tenant -> Device -> Agent, never by Agent alone."""

    def __init__(self, db: Session):
        self.db = db

    def get_device(self, *, device_id: uuid.UUID, tenant_id: uuid.UUID) -> Device:
        device = self.db.scalar(
            select(Device).where(
                Device.id == device_id,
                Device.tenant_id == tenant_id,
            )
        )
        if device is None:
            raise HTTPException(status_code=404, detail="Device not found")
        return device

    def get_agent_for_device(
        self,
        *,
        device_id: uuid.UUID,
        tenant_id: uuid.UUID,
        require_enabled: bool = True,
    ) -> tuple[Device, Agent]:
        device = self.get_device(device_id=device_id, tenant_id=tenant_id)
        agent = self.db.scalar(select(Agent).where(Agent.device_id == device.id))
        if agent is None or (require_enabled and (not agent.enabled or agent.revoked or agent.quarantined)):
            raise HTTPException(status_code=404, detail="Device agent unavailable")
        if agent.tenant_id != device.tenant_id:
            # A duplicated legacy ownership field must never grant access.
            raise HTTPException(status_code=404, detail="Device agent unavailable")
        return device, agent


    def get_device_for_agent_system(
        self,
        *,
        agent_id: uuid.UUID,
        require_enabled: bool = True,
    ) -> tuple[Device, Agent]:
        """Resolve an Agent through its canonical Device for trusted workers.

        This is not a tenant bypass: the Device must exist, have a tenant, and
        agree with the Agent's legacy tenant projection. User-facing callers
        must use get_device_for_agent(..., tenant_id=...).
        """
        row = self.db.execute(
            select(Device, Agent)
            .join(Agent, Agent.device_id == Device.id)
            .where(
                Agent.id == agent_id,
                Device.tenant_id.is_not(None),
                Agent.tenant_id == Device.tenant_id,
            )
        ).first()
        if row is None:
            raise HTTPException(status_code=404, detail="Device agent unavailable")
        device, agent = row
        if require_enabled and (not agent.enabled or agent.revoked or agent.quarantined):
            raise HTTPException(status_code=404, detail="Device agent unavailable")
        return device, agent


    def get_device_for_agent(
        self,
        *,
        agent_id: uuid.UUID,
        tenant_id: uuid.UUID,
    ) -> tuple[Device, Agent]:
        agent = self.db.scalar(select(Agent).where(Agent.id == agent_id))
        if agent is None or agent.device_id is None:
            raise HTTPException(status_code=404, detail="Device agent unavailable")
        return self.get_agent_for_device(device_id=agent.device_id, tenant_id=tenant_id)
