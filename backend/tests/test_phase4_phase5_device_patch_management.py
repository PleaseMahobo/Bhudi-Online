from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.endpoints import device_management, patch_management
from app.core import bootstrap
from app.core.dependencies import current_tenant_user
from app.core.access_tiers import require_mfa_for_actions
from app.database.session import get_db
from app.core.access_tiers import require_mfa_for_actions
from app.models.agent import Agent
from app.models.device import Device
from app.models.tenant import Tenant


def _build_client() -> tuple[TestClient, uuid.UUID]:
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
    device_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    db = factory()
    db.add(Tenant(id=tenant_id, name="Patch Tenant", created_at=now))
    db.flush()
    db.add(Device(
        id=device_id,
        tenant_id=tenant_id,
        hostname="patch-device-01",
        status="online",
        created_at=now,
        last_seen=now,
    ))
    db.add(Agent(
        id=uuid.uuid4(),
        device_id=device_id,
        tenant_id=tenant_id,
        hostname="patch-device-01",
        platform="linux",
        enabled=True,
        revoked=False,
        quarantined=False,
        registered_at=now,
        last_seen=now,
    ))
    db.commit()
    db.close()

    def override_get_db():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(device_management.router, prefix="/device-management")
    app.include_router(patch_management.router, prefix="/patch-management")
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[current_tenant_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), tenant_id=tenant_id
    )
    app.dependency_overrides[require_mfa_for_actions] = lambda: SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant_id)
    # tenant context for authenticated patch operations
    # current_tenant_user override above is shared by the patch router
    #
        id=uuid.uuid4(), tenant_id=tenant_id
    )
    return TestClient(app), device_id


def test_device_enrollment_approval_and_grouping_flow() -> None:
    client, _device_id = _build_client()

    enroll = client.post(
        "/device-management/enroll",
        json={
            "hostname": "finance-laptop",
            "platform": "windows",
            "ip": "10.0.0.42",
            "tags": ["finance", "laptop"],
        },
    )
    assert enroll.status_code == 200
    device = enroll.json()
    assert device["status"] == "pending_approval"

    discovered = client.get("/device-management/discovered")
    assert discovered.status_code == 200
    discovered_ids = [item["id"] for item in discovered.json()["devices"]]
    assert device["id"] in discovered_ids

    approved = client.post(f"/device-management/devices/{device['id']}/approve")
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"

    group = client.post(
        "/device-management/groups",
        json={"name": "Finance Devices", "description": "Finance team devices"},
    )
    assert group.status_code == 200

    dynamic_group = client.post(
        "/device-management/dynamic-groups",
        json={"name": "Windows Finance", "criteria": {"platform": "windows", "tags": ["finance"]}},
    )
    assert dynamic_group.status_code == 200

    tag = client.post("/device-management/tags", json={"name": "finance"})
    assert tag.status_code == 200

    policy = client.post(
        "/device-management/policies",
        json={"name": "Patch Baseline", "rules": {"approval_ring": "critical"}},
    )
    assert policy.status_code == 200

    profile = client.post(
        "/device-management/configuration-profiles",
        json={"name": "Base Security", "settings": {"encryption": True}},
    )
    assert profile.status_code == 200

    window = client.post(
        "/device-management/maintenance-windows",
        json={"name": "Nightly", "start": "22:00", "end": "23:00"},
    )
    assert window.status_code == 200


def test_patch_management_workflow_and_compliance_reporting() -> None:
    client, device_id = _build_client()

    scan = client.post(
        "/patch-management/scan",
        json={"platform": "linux", "packages": ["nginx", "openssh-server"]},
    )
    assert scan.status_code == 200
    payload = scan.json()
    assert payload["platform"] == "linux"
    assert len(payload["updates"]) >= 2

    ring = client.post(
        "/patch-management/rings",
        json={"name": "Critical", "tier": "critical"},
    )
    assert ring.status_code == 200

    rollout = client.post(
        "/patch-management/rollouts",
        json={"name": "Linux Patch Rollout", "ring_id": ring.json()["id"], "device_ids": [str(device_id)]},
    )
    assert rollout.status_code == 200
    assert rollout.json()["status"] == "planned"

    execute = client.post(f"/patch-management/rollouts/{rollout.json()['id']}/execute")
    assert execute.status_code == 200
    assert execute.json()["status"] == "in_progress"
    assert execute.json()["dispatch"]["queued_count"] == 1
    assert execute.json()["dispatch"]["skipped_count"] == 0

    rollback = client.post(f"/patch-management/rollouts/{rollout.json()['id']}/rollback")
    assert rollback.status_code == 200
    assert rollback.json()["status"] == "rolled_back"

    compliance = client.get("/patch-management/compliance")
    assert compliance.status_code == 200
    assert compliance.json()["summary"]["total_rollouts"] >= 1
    evidence = compliance.json()["evidence"]
    assert any(item["rollout_id"] == rollout.json()["id"] for item in evidence)


def test_rollout_policy_enforcement_blocks_mismatched_rings() -> None:
    client, device_id = _build_client()

    policy = client.post(
        "/device-management/policies",
        json={"name": "Critical Only", "rules": {"approval_ring": "critical"}},
    )
    assert policy.status_code == 200

    standard_ring = client.post(
        "/patch-management/rings",
        json={"name": "Standard", "tier": "standard"},
    )
    assert standard_ring.status_code == 200

    rollout = client.post(
        "/patch-management/rollouts",
        json={"name": "Blocked Rollout", "ring_id": standard_ring.json()["id"], "device_ids": [str(device_id)]},
    )
    assert rollout.status_code == 400
