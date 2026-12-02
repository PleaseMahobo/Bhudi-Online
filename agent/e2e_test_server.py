"""Tenant-authenticated local server for the real Python Agent E2E smoke test."""
from __future__ import annotations

import hashlib
import os
import uuid
from datetime import datetime, timezone

from fastapi import FastAPI
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.endpoints import agent_runtime
from app.core import bootstrap
from app.core.access_tiers import require_mfa_for_actions
from app.core.dependencies import require_tenant_user
from app.database.session import get_db
from app.models.agent_enrollment import AgentEnrollment
from app.models.msp import Organization, TenantSubscription
from app.models.tenant import Tenant
from app.models.user import User


engine = create_engine(
    "sqlite:///:memory:",
    future=True,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)


@event.listens_for(engine, "connect")
def _sqlite_functions(connection, _record):
    connection.create_function("now", 0, lambda: datetime.now(timezone.utc).isoformat())
    connection.create_function("gen_random_uuid", 0, lambda: str(uuid.uuid4()))


SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
bootstrap.engine = engine
bootstrap.SessionLocal = SessionLocal
bootstrap._bootstrap_metadata_for_engine().create_all(bind=engine)

tenant_id = uuid.uuid4()
now = datetime.now(timezone.utc)
enrollment_secret = os.environ.get("BHUDI_E2E_ENROLL_SECRET", "")
if not enrollment_secret:
    raise RuntimeError("BHUDI_E2E_ENROLL_SECRET is required for the real Agent E2E harness")

db = SessionLocal()
db.add(Tenant(id=tenant_id, name="Agent E2E Tenant", created_at=now))
organization = Organization(
    id=uuid.uuid4(),
    tenant_id=tenant_id,
    name="Agent E2E Organization",
    slug=f"agent-e2e-{tenant_id.hex[:12]}",
    created_at=now,
    updated_at=now,
)
db.add(organization)
db.flush()
db.add(TenantSubscription(
    id=uuid.uuid4(),
    tenant_id=tenant_id,
    organization_id=organization.id,
    status="active",
    seats=20,
    device_limit=20,
    created_at=now,
    updated_at=now,
))
db.add(AgentEnrollment(
    id=uuid.uuid4(),
    tenant_id=tenant_id,
    token_hash=hashlib.sha256(enrollment_secret.encode("utf-8")).hexdigest(),
    revoked=False,
    created_at=now,
))
db.commit()
db.close()

user = User(
    id=uuid.uuid4(),
    email="agent-e2e@example.com",
    tenant_id=tenant_id,
    active=True,
    mfa_enabled=True,
)


def override_db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


app = FastAPI(title="Bhudi Agent E2E Harness")
app.include_router(agent_runtime.router, prefix="/api/v1")
app.dependency_overrides[get_db] = override_db
app.dependency_overrides[require_mfa_for_actions] = lambda: user
app.dependency_overrides[require_tenant_user] = lambda: user


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
