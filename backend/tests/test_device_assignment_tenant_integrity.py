from __future__ import annotations

import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import bootstrap
from app.core.dependencies import require_tenant_user
from app.database.session import get_db
from app.api.v1.endpoints.device_assignment import router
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

    tenant_a, tenant_b = uuid.uuid4(), uuid.uuid4()
    org_a, org_a2, org_b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    site_a, site_a2, site_b = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    device_id = uuid.uuid4()
    user = User(id=uuid.uuid4(), email="tenant-a@example.com", active=True, tenant_id=tenant_a)

    db = factory()
    db.add_all([
        Tenant(id=tenant_a, name="Tenant A"),
        Tenant(id=tenant_b, name="Tenant B"),
        Organization(id=org_a, tenant_id=tenant_a, name="Org A", slug=f"org-a-{org_a.hex}"),
        Organization(id=org_a2, tenant_id=tenant_a, name="Org A2", slug=f"org-a2-{org_a2.hex}"),
        Organization(id=org_b, tenant_id=tenant_b, name="Org B", slug=f"org-b-{org_b.hex}"),
        Site(id=site_a, tenant_id=tenant_a, organization_id=org_a, name="Site A"),
        Site(id=site_a2, tenant_id=tenant_a, organization_id=org_a2, name="Site A2"),
        Site(id=site_b, tenant_id=tenant_b, organization_id=org_b, name="Site B"),
        Device(id=device_id, tenant_id=tenant_a, organization_id=org_a, site_id=site_a, hostname="tenant-a-pc"),
        user,
    ])
    db.commit()
    db.close()

    def override_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[require_tenant_user] = lambda: user
    return TestClient(app), factory, user, {
        "tenant_a": tenant_a, "tenant_b": tenant_b,
        "org_a": org_a, "org_a2": org_a2, "org_b": org_b,
        "site_a": site_a, "site_a2": site_a2, "site_b": site_b,
        "device": device_id,
    }


def test_organization_change_clears_old_site_atomically():
    client, factory, _user, ids = _client()
    response = client.patch(
        f"/devices/{ids['device']}/assignment",
        json={"organization_id": str(ids["org_a2"])},
    )
    assert response.status_code == 200
    assert response.json()["organization_id"] == str(ids["org_a2"])
    assert response.json()["site_id"] is None

    db = factory()
    device = db.get(Device, ids["device"])
    assert device.organization_id == ids["org_a2"]
    assert device.site_id is None
    db.close()


def test_site_assignment_infers_organization():
    client, _factory, _user, ids = _client()
    response = client.patch(
        f"/devices/{ids['device']}/assignment",
        json={"organization_id": None, "site_id": str(ids["site_a2"])},
    )
    assert response.status_code == 200
    assert response.json()["organization_id"] == str(ids["org_a2"])
    assert response.json()["site_id"] == str(ids["site_a2"])


def test_rejects_site_from_different_organization():
    client, _factory, _user, ids = _client()
    response = client.patch(
        f"/devices/{ids['device']}/assignment",
        json={"organization_id": str(ids["org_a"]), "site_id": str(ids["site_a2"])},
    )
    assert response.status_code == 409


def test_rejects_site_from_another_tenant():
    client, _factory, _user, ids = _client()
    response = client.patch(
        f"/devices/{ids['device']}/assignment",
        json={"site_id": str(ids["site_b"])},
    )
    assert response.status_code == 404


def test_rejects_device_from_another_tenant():
    client, factory, _user, ids = _client()
    db = factory()
    foreign_device_id = uuid.uuid4()
    db.add(Device(id=foreign_device_id, tenant_id=ids["tenant_b"], hostname="foreign-pc"))
    db.commit()
    db.close()

    response = client.patch(
        f"/devices/{foreign_device_id}/assignment",
        json={"organization_id": str(ids["org_b"])},
    )
    assert response.status_code == 404
