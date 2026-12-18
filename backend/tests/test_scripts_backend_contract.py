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
    app.include_router(scripts.automation_router, prefix="/api/v1")
    app.include_router(agent_runtime.router)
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


from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.models.agent import Agent
from app.models.agent_command import AgentCommand
from app.models.device import Device
from app.models.script import Script
from app.models.script_schedule import ScriptSchedule
from app.models.script_task import ScriptTask
from app.api.v1.endpoints import agent_runtime
from app.workers import script_automation_worker as worker_module


def _authorized_endpoint(session_factory, tenant):
    db = session_factory()
    device_id = uuid.uuid4()
    agent_id = uuid.uuid4()
    device = Device(
        id=device_id, tenant_id=tenant.id, hostname="scripts-ci-endpoint",
        status="online",
    )
    db.add(device)
    db.flush()
    agent = Agent(
        id=agent_id, agent_uuid=uuid.uuid4(), hostname="scripts-ci-endpoint",
        tenant_id=tenant.id, device_id=device_id, platform="windows",
        registration_state="approved", approved=True, trusted=True,
        enabled=True, revoked=False, quarantined=False, command_timeout=300,
    )
    db.add(agent)
    db.commit()
    db.close()
    return device_id, agent_id


def test_bulk_and_scheduled_scripts_dispatch_to_authorized_agent(monkeypatch):
    client, session_factory, user, tenant = _client_for_tenant()
    device_id, agent_id = _authorized_endpoint(session_factory, tenant)
    second_device_id, second_agent_id = _authorized_endpoint(session_factory, tenant)
    agent_tokens = {
        str(agent_id): "ci-script-agent-token-1",
        str(second_agent_id): "ci-script-agent-token-2",
    }
    for target_agent_id, target_token in agent_tokens.items():
        monkeypatch.setitem(agent_runtime._agents, target_agent_id, {
            "agent_id": target_agent_id, "agent_token": target_token,
            "hostname": "scripts-ci-endpoint", "platform": "windows",
            "status": "online", "commands_completed": 0, "commands_failed": 0,
        })
        monkeypatch.setitem(agent_runtime._commands, target_agent_id, [])

    created = client.post("/api/v1/scripts", json={
        "name": "CI endpoint check", "shell": "powershell",
        "content": "Write-Output 'bhudi-script-ci'",
    })
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]

    bulk = client.post(f"/api/v1/scripts/{script_id}/run", json={
        "device_ids": [str(device_id), str(second_device_id)], "timeout_seconds": 30, "max_retries": 1,
    })
    assert bulk.status_code == 200, bulk.text
    assert bulk.json()["queued"] == 2
    assert {item["device_id"] for item in bulk.json()["results"]} == {str(device_id), str(second_device_id)}
    for bulk_item in bulk.json()["results"]:
        target_agent_id = bulk_item["agent_id"]
        target_token = agent_tokens[target_agent_id]
        bulk_command_id = uuid.UUID(bulk_item["command_id"])
        db = session_factory()
        command = db.get(AgentCommand, bulk_command_id)
        assert command is not None
        assert command.command_type == "remote_script"
        assert command.payload["script"] == "Write-Output 'bhudi-script-ci'"
        db.close()
        pending = client.get(
            f"/runtime/agents/{target_agent_id}/commands/pending",
            params={"agent_token": target_token},
        )
        assert pending.status_code == 200, pending.text
        assert any(item["command_id"] == str(bulk_command_id) for item in pending.json()["commands"])
        completed = client.post(
            f"/runtime/agents/{target_agent_id}/commands/{bulk_command_id}/result",
            params={"agent_token": target_token},
            json={"exit_code": 0, "stdout": "bhudi-script-ci", "stderr": ""},
        )
        assert completed.status_code == 200, completed.text
        result = client.get(f"/api/v1/scripts/tasks/{bulk_item['task_id']}")
        assert result.status_code == 200, result.text
        assert result.json()["status"] == "success"
        assert result.json()["stdout"] == "bhudi-script-ci"
        assert result.json()["exit_code"] == 0

    compat = client.post("/api/v1/automation/run", json={
        "device_id": str(device_id), "script_name": "Legacy automation compatibility",
        "shell": "powershell", "content": "Write-Output 'automation-compat'",
    })
    assert compat.status_code == 200, compat.text
    compat_data = compat.json()["data"]
    db = session_factory()
    compat_command = db.get(AgentCommand, uuid.UUID(compat_data["command_id"]))
    assert compat_command is not None
    assert compat_command.agent_id == agent_id
    assert compat_command.command_type == "remote_script"
    assert compat_command.payload["script"] == "Write-Output 'automation-compat'"
    db.close()

    compat_task_id = compat_data["task_id"]
    compat_command_id = compat_data["command_id"]
    compat_pending = client.get(
        f"/runtime/agents/{agent_id}/commands/pending",
        params={"agent_token": agent_tokens[str(agent_id)]},
    )
    assert compat_pending.status_code == 200, compat_pending.text
    assert any(item["command_id"] == compat_command_id for item in compat_pending.json()["commands"])
    failed_once = client.post(
        f"/runtime/agents/{agent_id}/commands/{compat_command_id}/result",
        params={"agent_token": agent_tokens[str(agent_id)]},
        json={"exit_code": 1, "stdout": "", "stderr": "transient failure"},
    )
    assert failed_once.status_code == 200, failed_once.text
    db = session_factory()
    retry_task = db.get(ScriptTask, compat_task_id)
    assert retry_task.status == "retry_wait"
    assert retry_task.attempt_count == 1
    retry_task.next_retry_at = datetime(2000, 1, 1)
    db.add(retry_task)
    db.commit()
    db.close()
    monkeypatch.setattr(worker_module, "SessionLocal", session_factory)
    worker_module.ScriptAutomationWorker().process_due()
    db = session_factory()
    retry_task = db.get(ScriptTask, compat_task_id)
    assert retry_task.status == "queued", retry_task.error_output
    assert retry_task.attempt_count == 2
    retry_command_id = retry_task.agent_command_id
    db.close()
    retry_pending = client.get(
        f"/runtime/agents/{agent_id}/commands/pending",
        params={"agent_token": agent_tokens[str(agent_id)]},
    )
    assert retry_pending.status_code == 200, retry_pending.text
    assert any(item["command_id"] == str(retry_command_id) for item in retry_pending.json()["commands"])
    retry_success = client.post(
        f"/runtime/agents/{agent_id}/commands/{retry_command_id}/result",
        params={"agent_token": agent_tokens[str(agent_id)]},
        json={"exit_code": 0, "stdout": "retry succeeded", "stderr": ""},
    )
    assert retry_success.status_code == 200, retry_success.text
    retry_result = client.get(f"/api/v1/scripts/tasks/{compat_task_id}")
    assert retry_result.status_code == 200, retry_result.text
    assert retry_result.json()["status"] == "success"
    assert retry_result.json()["stdout"] == "retry succeeded"

    run_at = datetime.now(timezone.utc) + timedelta(minutes=5)
    scheduled = client.post(f"/api/v1/scripts/{script_id}/schedules", json={
        "device_ids": [str(device_id)], "run_at": run_at.isoformat(),
        "max_retries": 1,
    })
    assert scheduled.status_code == 201, scheduled.text
    schedule_id = uuid.UUID(scheduled.json()["id"])

    db = session_factory()
    schedule = db.get(ScriptSchedule, schedule_id)
    schedule.next_run_at = datetime(2000, 1, 1)
    db.add(schedule)
    db.commit()
    assert schedule.enabled is True
    assert schedule.next_run_at <= datetime.now()
    db.close()

    monkeypatch.setattr(worker_module, "SessionLocal", session_factory)
    worker_module.ScriptAutomationWorker().process_due()

    db = session_factory()
    schedule = db.get(ScriptSchedule, schedule_id)
    assert schedule.enabled is False
    assert schedule.last_run_at is not None
    scheduled_task = db.scalar(select(ScriptTask).where(
        ScriptTask.script_id == script_id,
        ScriptTask.device_id == device_id,
        ScriptTask.status == "queued",
    ).order_by(ScriptTask.created_at.desc()))
    assert scheduled_task is not None
    scheduled_command = db.get(AgentCommand, scheduled_task.agent_command_id)
    assert scheduled_command is not None
    assert scheduled_command.agent_id == agent_id
    assert scheduled_command.command_type == "remote_script"
    assert scheduled_command.payload["script"] == "Write-Output 'bhudi-script-ci'"
    scheduled_command_id = scheduled_command.id
    db.close()
    scheduled_pending = client.get(
        f"/runtime/agents/{agent_id}/commands/pending",
        params={"agent_token": agent_tokens[str(agent_id)]},
    )
    assert scheduled_pending.status_code == 200, scheduled_pending.text
    assert any(item["command_id"] == str(scheduled_command_id) for item in scheduled_pending.json()["commands"])
    scheduled_result = client.post(
        f"/runtime/agents/{agent_id}/commands/{scheduled_command_id}/result",
        params={"agent_token": agent_tokens[str(agent_id)]},
        json={"exit_code": 0, "stdout": "scheduled-script-ci", "stderr": ""},
    )
    assert scheduled_result.status_code == 200, scheduled_result.text
    task_result = client.get(f"/api/v1/scripts/tasks/{scheduled_task.id}")
    assert task_result.status_code == 200, task_result.text
    assert task_result.json()["status"] == "success"
    assert task_result.json()["stdout"] == "scheduled-script-ci"
    
