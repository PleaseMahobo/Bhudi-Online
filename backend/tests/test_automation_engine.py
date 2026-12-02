from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.endpoints import automation, agent_runtime, agent_runtime_portal
from app.core.bootstrap import _bootstrap_metadata_for_engine
from app.core.dependencies import current_tenant_user, require_tenant_user
from app.core.access_tiers import require_mfa_for_actions
from app.database.session import get_db
from app.models.agent import Agent
from app.models.device import Device
from app.models.incident import Incident
from app.models.tenant import Tenant


def _test_app(*, device_id: uuid.UUID, incident: bool = False):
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

    session_factory = sessionmaker(
        bind=engine, autoflush=False, autocommit=False, expire_on_commit=False
    )
    _bootstrap_metadata_for_engine().create_all(bind=engine)

    tenant_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    db = session_factory()
    db.add(Tenant(id=tenant_id, name="Automation Tenant", created_at=now))
    db.flush()
    db.add(Device(
        id=device_id,
        tenant_id=tenant_id,
        hostname="automation-device",
        status="online",
        created_at=now,
        last_seen=now,
    ))
    db.add(Agent(
        id=agent_id,
        device_id=device_id,
        tenant_id=tenant_id,
        hostname="automation-device",
        platform="windows",
        enabled=True,
        revoked=False,
        quarantined=False,
        enrollment_token="automation-agent-token",
        registered_at=now,
        last_seen=now,
    ))
    if incident:
        db.add(Incident(
            id="00000000-0000-0000-0000-000000000010",
            device_id=str(device_id),
            tenant_id=str(tenant_id),
            title="Test incident",
            severity="high",
            created_at=now,
            updated_at=now,
        ))
    db.commit()
    db.close()

    def override_get_db():
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    user = SimpleNamespace(id=uuid.uuid4(), tenant_id=tenant_id)
    app = FastAPI()
    app.include_router(agent_runtime_portal.router)
    app.include_router(agent_runtime.router)
    app.include_router(automation.router, prefix="/automation")
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[current_tenant_user] = lambda: user
    app.dependency_overrides[require_tenant_user] = lambda: user
    app.dependency_overrides[require_mfa_for_actions] = lambda: user
    return TestClient(app), agent_id


def test_automation_run_creates_script_task_and_log() -> None:
    device_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
    client, _agent_id = _test_app(device_id=device_id)
    response = client.post(
        "/automation/automation/run",
        json={
            "device_id": str(device_id),
            "script_name": "reboot-check",
            "content": "Write-Host 'ok'",
            "parameters": {"mode": "check"},
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "queued"
    assert payload["data"]["task_id"]
    command_id = payload["data"]["command_id"]
    agent_id = payload["data"]["agent_id"]
    headers = {"Authorization": "Bearer automation-agent-token"}
    pending = client.get(
        f"/runtime/agents/{agent_id}/commands/pending",
        headers=headers,
    )
    assert pending.status_code == 200, pending.text
    command = next(item for item in pending.json()["commands"] if item["command_id"] == command_id)
    acknowledged = client.post(
        f"/runtime/agents/{agent_id}/commands/{command_id}/ack",
        headers=headers,
        json={"status": "running"},
    )
    assert acknowledged.status_code == 200, acknowledged.text
    completed = client.post(
        f"/runtime/agents/{agent_id}/commands/{command_id}/result",
        headers=headers,
        json={"exit_code": 0, "stdout": "ok", "stderr": ""},
    )
    assert completed.status_code == 200, completed.text
    task = client.get(f"/automation/automation/tasks/{payload['data']['task_id']}")
    assert task.status_code == 200, task.text
    assert task.json()["status"] in {"succeeded", "success"}


def test_incident_run_updates_response_action_state() -> None:
    device_id = uuid.UUID("00000000-0000-0000-0000-000000000002")
    client, agent_id = _test_app(device_id=device_id, incident=True)
    create_response = client.post(
        "/automation/automation/run",
        json={
            "device_id": str(device_id),
            "script_name": "incident-check",
            "content": "Write-Host 'incident'",
            "incident_id": "00000000-0000-0000-0000-000000000010",
            "response_action": "containment",
        },
    )
    assert create_response.status_code == 200, create_response.text
    task_id = create_response.json()["data"]["task_id"]

    update_response = client.post(
        f"/automation/automation/tasks/{task_id}/state",
        params={"agent_id": str(agent_id)},
        headers={"Authorization": "Bearer automation-agent-token"},
        json={"status": "succeeded", "output": "completed", "exit_code": 0},
    )
    assert update_response.status_code == 200, update_response.text
    assert update_response.json()["data"]["response_action_status"] == "succeeded"
