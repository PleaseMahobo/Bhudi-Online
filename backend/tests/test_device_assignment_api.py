from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.endpoints import device_assignment, remote_access
from app.services.remote_session_manager import remote_session_manager
from app.core import bootstrap
from app.core.dependencies import require_tenant_user
from app.database.session import get_db
from app.models.agent import Agent
from app.models.device import Device
from app.models.msp import Organization, Site
from app.models.tenant import Tenant
from app.models.user import User


def _client():
    engine = create_engine(
        "sqlite:///:memory:",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    bootstrap.engine = engine
    bootstrap.SessionLocal = factory
    bootstrap._bootstrap_metadata_for_engine().create_all(bind=engine)

    db = factory()
    tenant = Tenant(id=uuid.uuid4(), name="Assignment Tenant", created_at=datetime.now(timezone.utc))
    other_tenant = Tenant(id=uuid.uuid4(), name="Other Tenant", created_at=datetime.now(timezone.utc))
    db.add_all([tenant, other_tenant])
    db.flush()
    organization = Organization(
        tenant_id=tenant.id, name="Org A", slug=f"org-a-{tenant.id.hex[:10]}", created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc)
    )
    foreign_org = Organization(
        tenant_id=other_tenant.id, name="Foreign Org", slug=f"foreign-{other_tenant.id.hex[:10]}", created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc)
    )
    db.add_all([organization, foreign_org])
    db.flush()
    site = Site(tenant_id=tenant.id, organization_id=organization.id, name="Site A", created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc))
    foreign_site = Site(
        tenant_id=other_tenant.id, organization_id=foreign_org.id, name="Foreign Site",
        created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc),
    )
    db.add_all([site, foreign_site])
    db.flush()

    device_id = uuid.uuid4()
    device = Device(
        id=device_id, tenant_id=tenant.id, organization_id=organization.id,
        site_id=site.id, hostname="managed-device", status="online", created_at=datetime.now(timezone.utc), last_seen=datetime.now(timezone.utc),
    )
    agent_id = uuid.uuid4()
    agent = Agent(
        id=agent_id, device_id=device_id, tenant_id=tenant.id,
        organization_id=organization.id, site_id=site.id,
        hostname="managed-device", enabled=True, revoked=False, quarantined=False, enrollment_token="agent-test-secret", registered_at=datetime.now(timezone.utc), last_seen=datetime.now(timezone.utc),
    )
    db.add_all([device, agent])
    db.commit()
    ids = {
        "tenant": tenant.id, "device": device_id, "agent": agent_id,
        "organization": organization.id, "foreign_org": foreign_org.id,
        "site": site.id, "foreign_site": foreign_site.id,
    }
    db.close()

    def override_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    user = User(id=uuid.uuid4(), email="assignment@example.com", tenant_id=tenant.id, active=True)
    app = FastAPI()
    app.include_router(device_assignment.router)
    app.include_router(remote_access.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[require_tenant_user] = lambda: user
    return TestClient(app), factory, ids


def test_organization_unassignment_clears_site_and_syncs_agent() -> None:
    client, factory, ids = _client()
    response = client.patch(
        f"/devices/{ids['device']}/assignment",
        json={"organization_id": None},
    )
    assert response.status_code == 200
    assert response.json()["organization_id"] is None
    assert response.json()["site_id"] is None

    db = factory()
    device = db.get(Device, ids["device"])
    agent = db.query(Agent).filter(Agent.device_id == ids["device"]).one()
    assert device.organization_id is None
    assert device.site_id is None
    assert agent.organization_id is None
    assert agent.site_id is None
    db.close()


def test_assignment_rejects_foreign_tenant_organization_and_site() -> None:
    client, _, ids = _client()
    org_response = client.patch(
        f"/devices/{ids['device']}/assignment",
        json={"organization_id": str(ids["foreign_org"])},
    )
    site_response = client.patch(
        f"/devices/{ids['device']}/assignment",
        json={"site_id": str(ids["foreign_site"])},
    )
    assert org_response.status_code == 404
    assert site_response.status_code == 404




def test_agent_remote_websocket_requires_device_bound_authorization() -> None:
    client, _, ids = _client()
    session = remote_session_manager.create_session(
        agent_id=ids["agent"],
        session_type="desktop",
        metadata={"tenant_id": str(ids["tenant"])},
    )
    with client.websocket_connect(
        f"/remote-access/sessions/{session.session_id}/agent/{ids['agent']}",
        headers={"Authorization": "Bearer agent-test-secret"},
    ) as websocket:
        attached = websocket.receive_json()
        assert attached["type"] == "session_attached"


def test_agent_remote_websocket_rejects_missing_credentials() -> None:
    client, _, ids = _client()
    session = remote_session_manager.create_session(
        agent_id=ids["device"],
        session_type="desktop",
        metadata={"tenant_id": str(ids["tenant"])},
    )
    try:
        with client.websocket_connect(
            f"/remote-access/sessions/{session.session_id}/agent/{ids['device']}"
        ):
            raise AssertionError("Unauthenticated Agent WebSocket was accepted")
    except Exception as exc:
        assert "4401" in str(exc) or getattr(exc, "code", None) == 4401
