"""Agent runtime authentication anchored to the canonical Device relationship."""
from __future__ import annotations

import secrets
import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.agent import Agent
from app.services.device_access_service import DeviceAccessService


def bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, separator, value = authorization.partition(" ")
    if separator and scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return None


def authenticate_agent(
    db: Session,
    *,
    agent_id: uuid.UUID,
    token: str | None,
) -> tuple[Agent, object]:
    """Validate credentials and resolve the currently attached Device.

    An Agent without an active Device is not allowed to heartbeat, poll commands,
    report results, or attach remote sessions.
    """
    agent = db.scalar(select(Agent).where(Agent.id == agent_id))
    stored = agent.enrollment_token if agent is not None else None
    if (
        agent is None
        or not agent.enabled
        or agent.revoked
        or agent.quarantined
        or not token
        or not stored
        or not secrets.compare_digest(token, stored)
        or agent.device_id is None
        or agent.tenant_id is None
    ):
        raise HTTPException(status_code=401, detail="Invalid agent credentials")

    device, current_agent = DeviceAccessService(db).get_agent_for_device(
        device_id=agent.device_id,
        tenant_id=agent.tenant_id,
    )
    if current_agent.id != agent.id:
        raise HTTPException(status_code=401, detail="Invalid agent credentials")
    return current_agent, device
