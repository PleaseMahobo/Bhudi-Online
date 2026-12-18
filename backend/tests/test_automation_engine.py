from __future__ import annotations

import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.endpoints import automation
from app.core.access_tiers import require_mfa_for_actions
from app.core.bootstrap import _bootstrap_metadata_for_engine
from app.database.session import get_db
from app.models.agent import Agent
from app.models.agent_command import AgentCommand
from app.models.device import Device
from app.models.incident import Incident
from app.models.response_action import ResponseAction
from app.models.script_task import ScriptTask
from app.models.tenant import Tenant
from app.models.user import User


def _build_client():
    engine = create_engine(
        "sqlite:///:memory:", future=True,
        connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    session_factory = sessionmaker(
        bind=engine, autoflush=False, autocommit=False, expire_on_commit=False,
    )
    _bootstrap_metadata_for_engine().create_all(bind=engine)
    db = session_factory()
    tenant = Tenant(id=uuid.uuid4(), name="Automation test tenant")
    db.add(tenant)
    db.flush()
    user = User(
        email=f"automation-{uuid.uuid4()}@example.invalid",
        password_hash="test-hash", tenant_id=tenant.id, mfa_enabled=True,
    )
    device_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    device = Device(id=device_id, tenant_id=tenant.id, hostname="automation-ci-endpoint", status="online")
    db.add_all([user, device])
    db.flush()
    agent = Agent(
        id=agent_id, agent_uuid=uuid.uuid4(), hostname="automation-ci-endpoint",
        tenant_id=tenant.id, device_id=device_id, platform="windows",
        registration_state="approved", approved=True, trusted=True,
        enabled=True, revoked=False, quarantined=False, command_timeout=300,
    )
    incident_id = uuid.uuid4()
    incident = Incident(
        id=str(incident_id), device_id=str(device_id), tenant_id=str(tenant.id),
        title="Automation integration test", severity="high",
    )
    db.add_all([agent, incident])
    db.commit()
    db.refresh(user)
    db.close()

    def override_get_db():
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(automation.router, prefix="/automation")
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[require_mfa_for_actions] = lambda: user
    return TestClient(app), session_factory, user, tenant, device_id, agent_id, incident_id


def test_automation_run_dispatches_to_canonical_agent():
    client, session_factory, user, tenant, device_id, agent_id, _ = _build_client()
    response = client.post("/automation/automation/run", json={
        "device_id": str(device_id), "script_name": "reboot-check",
        "content": "Write-Host 'ok'", "parameters": {"mode": "check"},
    })
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "queued"
    assert payload["data"]["task_id"]
    assert payload["data"]["agent_id"] == str(agent_id)

    db = session_factory()
    task = db.get(ScriptTask, payload["data"]["task_id"])
    command = db.get(AgentCommand, uuid.UUID(payload["data"]["command_id"]))
    assert task is not None and task.tenant_id == tenant.id
    assert task.device_id == device_id
    assert command is not None and command.agent_id == agent_id
    assert command.command_type == "remote_script"
    assert command.payload["script"] == "Write-Host 'ok'"
    db.close()


def test_incident_run_updates_response_action_state():
    client, session_factory, user, tenant, device_id, agent_id, incident_id = _build_client()
    create_response = client.post("/automation/automation/run", json={
        "device_id": str(device_id), "script_name": "incident-check",
        "content": "Write-Host 'incident'", "incident_id": str(incident_id),
        "response_action": "containment",
    })
    assert create_response.status_code == 200, create_response.text
    task_id = create_response.json()["data"]["task_id"]
    response_action_id = create_response.json()["data"]["response_action_id"]

    update_response = client.post(
        f"/automation/automation/tasks/{task_id}/state",
        json={"status": "succeeded", "output": "completed", "exit_code": 0},
    )
    assert update_response.status_code == 200, update_response.text
    updated_payload = update_response.json()
    assert updated_payload["data"]["response_action_status"] in {"success", "succeeded"}

    db = session_factory()
    response_action = db.get(ResponseAction, response_action_id)
    assert response_action is not None
    assert response_action.status in {"success", "succeeded"}
    task = db.get(ScriptTask, task_id)
    assert task is not None and task.status in {"success", "succeeded"}
    db.close()
