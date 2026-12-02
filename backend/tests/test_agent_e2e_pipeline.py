from __future__ import annotations

from datetime import datetime, timezone
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.endpoints import agent_runtime, agent_runtime_portal
from app.core import bootstrap
from app.core.access_tiers import require_mfa_for_actions
from app.core.dependencies import require_tenant_user
from app.database.session import get_db
from app.models.tenant import Tenant
from app.models.msp import Organization, TenantSubscription
from app.models.agent_enrollment import AgentEnrollment
from app.models.user import User
from app.services.agent_enrollment_service import AgentEnrollmentService


def _client() -> tuple[TestClient, str]:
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
    db.add(Tenant(id=tenant_id, name="Pipeline Tenant", created_at=now))
    organization = Organization(
        id=uuid.uuid4(), tenant_id=tenant_id, name="Pipeline Org",
        slug=f"pipeline-{tenant_id.hex[:12]}", created_at=now, updated_at=now,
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
        email="pipeline@example.com",
        tenant_id=tenant_id,
        active=True,
        mfa_enabled=True,
    )
    app = FastAPI()
    app.include_router(agent_runtime_portal.router)
    app.include_router(agent_runtime.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[require_mfa_for_actions] = lambda: user
    app.dependency_overrides[require_tenant_user] = lambda: user
    return TestClient(app), enrollment_secret


def test_enrollment_heartbeat_command_result_pipeline() -> None:
    client, enrollment_secret = _client()
    enrolled = client.post(
        "/runtime/enroll",
        json={
            "hostname": "pipeline-agent",
            "agent_version": "1.2.0",
            "platform": "linux",
            "enrollment_secret": enrollment_secret,
        },
    )
    assert enrolled.status_code == 200, enrolled.text
    identity = enrolled.json()
    headers = {"Authorization": f"Bearer {identity['agent_token']}"}

    heartbeat = client.post(
        "/runtime/heartbeat",
        headers=headers,
        json={
            "agent_id": identity["agent_id"],
            "status": "online",
            "cpu_percent": 22.5,
            "memory_percent": 41.0,
            "disk_percent": 55.0,
            "hostname": "pipeline-agent",
        },
    )
    assert heartbeat.status_code == 200, heartbeat.text
    assert heartbeat.json()["ok"] is True

    queued = client.post(
        f"/runtime/agents/{identity['agent_id']}/commands",
        json={"command": "install nginx", "shell": True},
    )
    assert queued.status_code == 200, queued.text
    command = queued.json()
    assert command["execution_profile"]["platform_family"] == "linux"
    assert "apt-get install -y nginx" in command["execution_profile"]["translated_command"]

    pending = client.get(
        f"/runtime/agents/{identity['agent_id']}/commands/pending",
        headers=headers,
    )
    assert pending.status_code == 200, pending.text
    assert pending.json()["commands"][0]["status"] == "pending"
    acknowledged = client.post(
        f"/runtime/agents/{identity['agent_id']}/commands/{command['command_id']}/ack",
        headers=headers,
        json={"status": "running"},
    )
    assert acknowledged.status_code == 200, acknowledged.text

    completed = client.post(
        f"/runtime/agents/{identity['agent_id']}/commands/{command['command_id']}/result",
        headers=headers,
        json={"exit_code": 0, "stdout": "installed", "stderr": ""},
    )
    assert completed.status_code == 200, completed.text
    assert completed.json()["status"] == "completed"

    details = client.get(f"/runtime/agents/{identity['agent_id']}")
    assert details.status_code == 200, details.text
    assert details.json()["status"] == "online"
    assert details.json()["commands_completed"] == 1
    assert details.json()["cpu_percent"] == 22.5
