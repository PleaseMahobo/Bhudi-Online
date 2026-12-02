from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.endpoints import remote_access
from app.core import bootstrap
from app.core.access_tiers import require_mfa_for_actions
from app.core.dependencies import get_current_user
from app.database.session import get_db
from app.models.agent import Agent
from app.models.device import Device
from app.models.tenant import Tenant
from app.models.user import User


TEST_AGENT_ID = "44444444-4444-4444-8444-44444444444d"
AGENT_TOKEN = "remote-input-agent-token"


def _build_client() -> TestClient:
    engine = create_engine(
        "sqlite:///:memory:",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    bootstrap.engine = engine
    bootstrap.SessionLocal = session_factory
    bootstrap._bootstrap_metadata_for_engine().create_all(bind=engine)

    tenant_id = uuid.uuid4()
    device_id = uuid.uuid4()
    user_id = uuid.uuid4()
    db = session_factory()
    db.add(Tenant(id=tenant_id, name="Remote Input Tenant", created_at=datetime.now(timezone.utc)))
    db.flush()
    db.add(Device(
        id=device_id,
        tenant_id=tenant_id,
        hostname="input-agent-01",
        status="online",
        created_at=datetime.now(timezone.utc),
        last_seen=datetime.now(timezone.utc),
    ))
    db.add(Agent(
        id=uuid.UUID(TEST_AGENT_ID),
        device_id=device_id,
        tenant_id=tenant_id,
        hostname="input-agent-01",
        platform="windows",
        approved=True,
        enabled=True,
        revoked=False,
        quarantined=False,
        enrollment_token=AGENT_TOKEN,
        registered_at=datetime.now(timezone.utc),
        last_seen=datetime.now(timezone.utc),
        command_timeout=300,
    ))
    db.commit()
    db.close()

    def override_get_db():
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(remote_access.router)
    app.dependency_overrides[get_db] = override_get_db
    test_user = User(
        id=user_id,
        email="input@example.com",
        tenant_id=tenant_id,
        active=True,
        mfa_enabled=True,
    )
    app.dependency_overrides[get_current_user] = lambda: test_user
    app.dependency_overrides[require_mfa_for_actions] = lambda: test_user

    # WebSocket authentication resolves the same Supabase/legacy token path
    # as HTTP. Keep this unit test independent of a real identity provider.
    remote_access.resolve_user_from_access_token = lambda _db, _token: test_user
    client = TestClient(app)
    client.cookies.set("access_token", "test-user-access-token")
    return client


def test_authenticated_input_channel_is_separate_and_timestamped() -> None:
    client = _build_client()
    queued = client.post(
        "/remote-access/desktop",
        json={"agent_id": TEST_AGENT_ID, "session_mode": "control", "display_protocol": "native"},
    )
    assert queued.status_code == 201, queued.text
    response = queued.json()
    session_id = response["session_id"]
    input_token = response["payload"]["input_token"]
    assert input_token

    agent_headers = {"Authorization": f"Bearer {AGENT_TOKEN}"}
    with client.websocket_connect(f"/remote-access/sessions/{session_id}/dashboard") as dashboard_ws:
        dashboard_ws.receive_json()
        with client.websocket_connect(
            f"/remote-access/sessions/{session_id}/agent/{TEST_AGENT_ID}",
            headers=agent_headers,
        ) as agent_ws:
            agent_ws.receive_json()
            dashboard_ws.receive_json()

            with client.websocket_connect(
                f"/remote-access/sessions/{session_id}/dashboard?channel=input&token={input_token}"
            ) as input_dashboard_ws:
                assert input_dashboard_ws.receive_json()["type"] == "input_channel_ready"
                with client.websocket_connect(
                    f"/remote-access/sessions/{session_id}/agent/{TEST_AGENT_ID}?channel=input&token={input_token}",
                    headers=agent_headers,
                ) as input_agent_ws:
                    assert input_agent_ws.receive_json()["type"] == "input_channel_ready"

                    input_dashboard_ws.send_json(
                        {
                            "type": "mousedown",
                            "event_id": "input-test-1",
                            "browser_sent_at_ms": 1000,
                            "x": 0.25,
                            "y": 0.5,
                        }
                    )
                    forwarded = input_agent_ws.receive_json()
                    assert forwarded["type"] == "input"
                    payload = forwarded["payload"]
                    assert payload["type"] == "mousedown"
                    assert payload["event_id"] == "input-test-1"
                    assert payload["browser_sent_at_ms"] == 1000
                    assert isinstance(payload["backend_received_at_ms"], int)

                    input_agent_ws.send_json(
                        {
                            "type": "input_ack",
                            "session_id": session_id,
                            "event_id": "input-test-1",
                            "browser_sent_at_ms": 1000,
                            "backend_received_at_ms": payload["backend_received_at_ms"],
                            "agent_received_at_ms": 1010,
                            "windows_input_at_ms": 1011,
                            "ack_sent_at_ms": 1012,
                        }
                    )
                    ack = input_dashboard_ws.receive_json()
                    assert ack["type"] == "input_ack"
                    assert ack["event_id"] == "input-test-1"
                    assert ack["windows_input_at_ms"] == 1011


def test_input_channel_rejects_invalid_session_credential() -> None:
    client = _build_client()
    queued = client.post(
        "/remote-access/desktop",
        json={"agent_id": TEST_AGENT_ID, "session_mode": "control", "display_protocol": "native"},
    )
    assert queued.status_code == 201
    session_id = queued.json()["session_id"]

    with client.websocket_connect(
        f"/remote-access/sessions/{session_id}/dashboard?channel=input&token=not-the-session-token"
    ) as ws:
        assert ws.receive_json()["type"] == "error"
