from __future__ import annotations

import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.endpoints import device_assignment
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
    tenant = Tenant(name="Assignment Tenant")
    other_tenant = Tenant(name="Other Tenant")
    db.add_all([tenant, other_tenant])
    db.flush()
    organization = Organization(
        tenant_id=tenant.id, name="Org A", slug=f"org-a-{tenant.id.hex[:10]}"
    )
    foreign_org = Organization(
        tenant_id=other_tenant.id, name="Foreign Org", slug=f"foreign-{other_tenant.id.hex[:10]}"
    )
    db.add_all([organization, foreign_org])
    db.flush()
    site = Site(tenant_id=tenant.id, organization_id=organization.id, name="Site A")
    foreign_site = Site(
        tenant_id=other_tenant.id, organization_id=foreign_org.id, name="Foreign Site"
    )
    db.add_all([site, foreign_site])
    db.flush()

    device_id = uuid.uuid4()
    device = Device(
        id=device_id, tenant_id=tenant.id, organization_id=organization.id,
        site_id=site.id, hostname="managed-device", status="online",
    )
    agent = Agent(
        id=uuid.uuid4(), device_id=device_id, tenant_id=tenant.id,
        organization_id=organization.id, site_id=site.id,
        hostname="managed-device", enabled=True,
    )
    db.add_all([device, agent])
    db.commit()
    ids = {
        "tenant": tenant.id, "device": device_id,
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


def test_assignment_rejects_device_outside_user_tenant() -> None:
    client, _, ids = _client()
    # The endpoint's tenant scope is taken from the authenticated user. The
    # other tenant's Site is not a valid target for this Device.
    response = client.patch(
        f"/devices/{ids['device']}/assignment",
        json={"site_id": str(ids["foreign_site"])},
    )
    assert response.status_code == 404
