from __future__ import annotations

from datetime import datetime, timezone
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.endpoints import agent_runtime, agent_runtime_portal, software_deployment
from app.core import bootstrap
from app.core.access_tiers import require_mfa_for_actions
from app.core.dependencies import require_tenant_user
from app.database.session import get_db
from app.models.tenant import Tenant
from app.models.msp import Organization, TenantSubscription
from app.models.agent_enrollment import AgentEnrollment
from app.models.user import User
from app.services.agent_enrollment_service import AgentEnrollmentService


def build_agent_test_client() -> tuple[TestClient, str]:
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

    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    bootstrap.engine = engine
    bootstrap.SessionLocal = factory
    bootstrap._bootstrap_metadata_for_engine().create_all(bind=engine)

    tenant_id = uuid.uuid4()
    db = factory()
    now = datetime.now(timezone.utc)
    db.add(Tenant(id=tenant_id, name="Agent Test Tenant", created_at=now))
    organization = Organization(
        id=uuid.uuid4(), tenant_id=tenant_id, name="Agent Test Org",
        slug=f"agent-test-{tenant_id.hex[:12]}", created_at=now, updated_at=now,
    )
    db.add(organization)
    db.flush()
    db.add(TenantSubscription(
        id=uuid.uuid4(), tenant_id=tenant_id, organization_id=organization.id,
        status="active", seats=100, device_limit=100, created_at=now, updated_at=now,
    ))
    db.commit()
    enrollment_secret, _record = AgentEnrollmentService(db).create(tenant_id)
    verified = AgentEnrollmentService(db).consume(enrollment_secret)
    assert verified.tenant_id == tenant_id
    db.close()

    def override_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    user = User(
        id=uuid.uuid4(),
        email="agent-test@example.com",
        tenant_id=tenant_id,
        active=True,
        mfa_enabled=True,
    )
    app = FastAPI()
    app.include_router(agent_runtime_portal.router)
    app.include_router(agent_runtime.router)
    app.include_router(software_deployment.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[require_tenant_user] = lambda: user
    app.dependency_overrides[require_mfa_for_actions] = lambda: user
    return TestClient(app), enrollment_secret
