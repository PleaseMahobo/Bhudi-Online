from __future__ import annotations

import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.endpoints import scripts
from app.core.access_tiers import require_mfa_for_actions
from app.core.bootstrap import _bootstrap_metadata_for_engine
from app.core.dependencies import get_current_user
from app.database.session import get_db
from app.models.tenant import Tenant
from app.models.user import User


def _client_for_tenant():
    engine = create_engine(
        "sqlite:///:memory:", future=True,
        connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    session_factory = sessionmaker(
        bind=engine, autoflush=False, autocommit=False, expire_on_commit=False,
    )
    _bootstrap_metadata_for_engine().create_all(bind=engine)
    db = session_factory()
    tenant = Tenant(id=uuid.uuid4(), name="Scripts test tenant")
    db.add(tenant)
    db.flush()
    user = User(
        email="scripts-test@example.invalid", password_hash="test-hash",
        tenant_id=tenant.id, mfa_enabled=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    db.close()

    def override_db():
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(scripts.router, prefix="/api/v1")
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[require_mfa_for_actions] = lambda: user
    return TestClient(app), session_factory, user, tenant


def test_saved_scripts_are_tenant_scoped_and_editable():
    client, session_factory, user, tenant = _client_for_tenant()
    created = client.post("/api/v1/scripts", json={
        "name": "Inventory", "description": "Read-only inventory",
        "shell": "powershell", "content": "Get-ComputerInfo",
    })
    assert created.status_code == 201
    script_id = created.json()["id"]
    assert created.json()["tenant_id"] == str(tenant.id)

    listed = client.get("/api/v1/scripts")
    assert listed.status_code == 200
    assert listed.json()["count"] == 1

    updated = client.patch(f"/api/v1/scripts/{script_id}", json={"name": "Inventory v2"})
    assert updated.status_code == 200
    assert updated.json()["name"] == "Inventory v2"

    # A script owned by another tenant must not be readable or editable.
    db = session_factory()
    other_tenant = Tenant(id=uuid.uuid4(), name="Other tenant")
    db.add(other_tenant)
    db.flush()
    from app.models.script import Script
    other_script = Script(
        tenant_id=other_tenant.id, name="Private", shell="bash", content="id",
    )
    db.add(other_script)
    db.commit()
    other_id = other_script.id
    db.close()

    assert client.get(f"/api/v1/scripts/{other_id}").status_code == 404
    assert client.patch(f"/api/v1/scripts/{other_id}", json={"name": "stolen"}).status_code == 404
    assert client.delete(f"/api/v1/scripts/{script_id}").status_code == 204
    assert client.get(f"/api/v1/scripts/{script_id}").status_code == 404


def test_script_validation_rejects_unsupported_interpreter():
    client, _, _, _ = _client_for_tenant()
    response = client.post("/api/v1/scripts", json={
        "name": "bad", "shell": "cmd.exe", "content": "whoami",
    })
    assert response.status_code == 422
