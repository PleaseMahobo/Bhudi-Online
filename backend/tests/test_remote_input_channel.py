from __future__ import annotations

import uuid
from collections import deque
from datetime import datetime, timezone

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.endpoints import remote_access
from app.core import bootstrap
from app.core.access_tiers import require_mfa_for_actions
from app.core.dependencies import get_current_user
from app.core.jwt import create_access_token
from app.database.session import get_db
from app.services import remote_access_service
from app.services.remote_session_manager import RemoteSessionManager
from app.models.agent import Agent
from app.models.device import Device
from app.models.tenant import Tenant
from app.models.user import User


TEST_AGENT_ID = "44444444-4444-4444-8444-44444444444d"
TEST_AGENT_TOKEN = "remote-input-test-agent-token"


def _build_client() -> TestClient:
    # The production manager is process-global; give each test client an isolated
    # session registry so unrelated tests cannot leave stale WebSocket owners behind.
    test_session_manager = RemoteSessionManager()
    remote_access.remote_session_manager = test_session_manager
    remote_access_service.remote_session_manager = test_session_manager
    engine = create_engine(
        "sqlite:///:memory:",
        future=True,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    # PostgreSQL server_default=now() is used by several mapped tables.
    # Register the equivalent SQLite function for this isolated test engine.
    @event.listens_for(engine, "connect")
    def _register_sqlite_now(dbapi_connection, _connection_record):
        dbapi_connection.create_function(
            "now",
            0,
            lambda: datetime.now(timezone.utc).replace(tzinfo=None).isoformat(" "),
        )
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    bootstrap.engine = engine
    bootstrap.SessionLocal = session_factory
    metadata = bootstrap._bootstrap_metadata_for_engine()
    copied_agent_device_fks = {
        fk.target_fullname for fk in metadata.tables["agents"].c.device_id.foreign_keys
    }
    assert "devices.id" in copied_agent_device_fks
    metadata.create_all(bind=engine)

    db = session_factory()
    tenant_id = uuid.uuid4()
    device_id = uuid.uuid4()
    db.add(Tenant(id=tenant_id, name="Remote input test tenant"))
    db.add(
        Device(
            id=device_id,
            tenant_id=tenant_id,
            hostname="input-agent-01",
            status="online",
        )
    )
    db.add(
        Agent(
            id=uuid.UUID(TEST_AGENT_ID),
            device_id=device_id,
            tenant_id=tenant_id,
            hostname="input-agent-01",
            platform="windows",
            enrollment_token=TEST_AGENT_TOKEN,
            approved=True,
            trusted=True,
            registration_state="approved",
            enabled=True,
            revoked=False,
            quarantined=False,
            trust_level="trusted",
            command_timeout=300,
        )
    )
    test_user = User(
        id=uuid.uuid4(),
        email="input@example.com",
        password_hash="test-password-hash",
        active=True,
        mfa_enabled=True,
        tenant_id=tenant_id,
    )
    db.add(test_user)
    db.commit()
    db.close()

    with session_factory() as verify_db:
        persisted_agent = verify_db.get(Agent, uuid.UUID(TEST_AGENT_ID))
        assert persisted_agent is not None
        assert persisted_agent.device_id == device_id
        assert persisted_agent.enabled is True
        assert persisted_agent.revoked is False
        assert persisted_agent.quarantined is False
        assert persisted_agent.approved is True
        assert persisted_agent.trusted is True
        assert persisted_agent.registration_state == "approved"

    def override_get_db():
        session = session_factory()
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(remote_access.router)
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: test_user
    app.dependency_overrides[require_mfa_for_actions] = lambda: test_user
    client = TestClient(app)
    client.cookies.set("access_token", create_access_token(subject=str(test_user.id)))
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
    assert "input_token" not in response["payload"]
    dashboard_token = response["dashboard_token"]
    assert dashboard_token
    session_state = remote_access.remote_session_manager.get_session(session_id)
    assert session_state is not None
    input_token = session_state.input_token

    with client.websocket_connect(f"/remote-access/sessions/{session_id}/dashboard") as dashboard_ws:
        dashboard_ws.receive_json()
        with client.websocket_connect(
            f"/remote-access/sessions/{session_id}/agent/{TEST_AGENT_ID}",
            headers={"Authorization": f"Bearer {TEST_AGENT_TOKEN}"},
        ) as agent_ws:
            agent_ws.receive_json()
            dashboard_ws.receive_json()
            agent_ws.send_json({"type": "desktop_ready", "capabilities": ["keyboard_physical_v1", "clipboard_text_v1"]})
            dashboard_ws.receive_json()

            # The input channel must authenticate with its scoped session token,
            # not depend on the portal's access_token cookie being present on the
            # API-origin WebSocket handshake.
            client.cookies.delete("access_token")
            # Dashboard/video socket also uses the scoped session capability.
            with client.websocket_connect(
                f"/remote-access/sessions/{session_id}/dashboard?channel=dashboard&token={dashboard_token}"
            ) as scoped_dashboard_ws:
                assert scoped_dashboard_ws.receive_json()["type"] == "session_state"
            with client.websocket_connect(
                f"/remote-access/sessions/{session_id}/dashboard?channel=input&token={dashboard_token}"
            ) as input_dashboard_ws:
                assert input_dashboard_ws.receive_json()["type"] == "input_channel_ready"
                with client.websocket_connect(
                    f"/remote-access/sessions/{session_id}/agent/{TEST_AGENT_ID}?channel=input&token={input_token}",
                    headers={"Authorization": f"Bearer {TEST_AGENT_TOKEN}"},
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

                    input_agent_ws.send_json({
                        "type": "input_error",
                        "session_id": session_id,
                        "event_id": "input-test-2",
                        "message": "unsupported key",
                    })
                    failure = input_dashboard_ws.receive_json()
                    assert failure["type"] == "input_error"
                    assert failure["event_id"] == "input-test-2"


def test_input_channel_rejects_invalid_session_credential() -> None:
    client = _build_client()
    queued = client.post(
        "/remote-access/desktop",
        json={"agent_id": TEST_AGENT_ID, "session_mode": "control", "display_protocol": "native"},
    )
    session_id = queued.json()["session_id"]

    # Invalid scoped credentials are rejected during the WebSocket handshake.
    # TestClient surfaces that as WebSocketDisconnect while entering the context.
    try:
        with client.websocket_connect(
            f"/remote-access/sessions/{session_id}/dashboard?channel=input&token=not-the-session-token"
        ):
            raise AssertionError("invalid input token unexpectedly opened a WebSocket")
    except WebSocketDisconnect as exc:
        assert exc.code == 4401



def test_agent_device_relationship_uses_canonical_device_foreign_key() -> None:
    device_foreign_keys = {
        foreign_key.target_fullname
        for foreign_key in Agent.__table__.c.device_id.foreign_keys
    }
    assert "devices.id" in device_foreign_keys
    assert Device.agent.property.back_populates == "device"
    assert Agent.device.property.back_populates == "agent"



def test_clipboard_relay_is_session_scoped_bounded_and_not_transcribed() -> None:
    client = _build_client()
    queued = client.post(
        "/remote-access/desktop",
        json={"agent_id": TEST_AGENT_ID, "session_mode": "control", "display_protocol": "native"},
    )
    assert queued.status_code == 201, queued.text
    session_id = queued.json()["session_id"]
    dashboard_token = queued.json()["dashboard_token"]

    with client.websocket_connect(
        f"/remote-access/sessions/{session_id}/dashboard?channel=dashboard&token={dashboard_token}"
    ) as dashboard_ws:
        assert dashboard_ws.receive_json()["type"] == "session_state"
        with client.websocket_connect(
            f"/remote-access/sessions/{session_id}/agent/{TEST_AGENT_ID}",
            headers={"Authorization": f"Bearer {TEST_AGENT_TOKEN}"},
        ) as agent_ws:
            assert agent_ws.receive_json()["type"] == "session_attached"
            dashboard_ws.receive_json()  # agent_connected
            agent_ws.send_json({"type": "desktop_ready", "capabilities": ["keyboard_physical_v1", "clipboard_text_v1"]})
            dashboard_ws.receive_json()  # desktop_ready
            dashboard_ws.send_json({
                "type": "clipboard_set",
                "request_id": "clipboard-before-opt-in",
                "origin_id": "portal-test",
                "data": "must not be relayed",
            })
            denied = dashboard_ws.receive_json()
            assert denied["type"] == "clipboard_ack"
            assert denied["status"] == "error"
            assert "not enabled" in denied["message"]
            dashboard_ws.send_json({"type": "clipboard_enable", "enabled": True})
            permission = dashboard_ws.receive_json()
            assert permission["type"] == "clipboard_permission"
            assert permission["enabled"] is True
            dashboard_ws.send_json({
                "type": "clipboard_set",
                "request_id": "clipboard-set-1",
                "origin_id": "portal-test",
                "data": "line one\nZażółć 世界",
            })
            forwarded = agent_ws.receive_json()
            assert forwarded["type"] == "dashboard_message"
            assert forwarded["payload"]["type"] == "clipboard_set"
            assert forwarded["payload"]["request_id"] == "clipboard-set-1"
            assert forwarded["payload"]["data"] == "line one\nZażółć 世界"

            agent_ws.send_json({
                "type": "clipboard_ack",
                "session_id": session_id,
                "request_id": "clipboard-set-1",
                "status": "ok",
                "op": "clipboard_set",
            })
            ack = dashboard_ws.receive_json()
            assert ack["type"] == "clipboard_ack"
            assert ack["request_id"] == "clipboard-set-1"
            assert ack["status"] == "ok"

            dashboard_ws.send_json({
                "type": "clipboard_set",
                "request_id": "clipboard-set-1",
                "origin_id": "portal-test",
                "data": "duplicate must not be relayed",
            })
            duplicate = dashboard_ws.receive_json()
            assert duplicate["type"] == "clipboard_ack"
            assert duplicate["status"] == "error"
            assert "Duplicate" in duplicate["message"]

            dashboard_ws.send_json({
                "type": "clipboard_set",
                "request_id": "clipboard-too-large",
                "origin_id": "portal-test",
                "data": "x" * 65537,
            })
            rejected = dashboard_ws.receive_json()
            assert rejected["type"] == "clipboard_ack"
            assert rejected["request_id"] == "clipboard-too-large"
            assert rejected["status"] == "error"
            assert "64 KiB" in rejected["message"]

            dashboard_ws.send_json({
                "type": "clipboard_get",
                "request_id": "clipboard-read-1",
                "origin_id": "portal-test",
            })
            read_request = agent_ws.receive_json()
            assert read_request["type"] == "dashboard_message"
            assert read_request["payload"]["type"] == "clipboard_get"
            agent_ws.send_json({
                "type": "clipboard_data",
                "session_id": session_id,
                "request_id": "clipboard-read-1",
                "status": "ok",
                "format": "text",
                "data": "private clipboard contents",
            })
            received = dashboard_ws.receive_json()
            assert received["type"] == "clipboard_data"
            assert received["data"] == "private clipboard contents"

    state = remote_access.remote_session_manager.get_session(session_id)
    assert state is not None
    assert all("private clipboard contents" not in str(item) for item in state.transcript)



def test_disconnected_input_channel_returns_error_instead_of_queueing_keys() -> None:
    client = _build_client()
    queued = client.post(
        "/remote-access/desktop",
        json={"agent_id": TEST_AGENT_ID, "session_mode": "control", "display_protocol": "native"},
    )
    session_id = queued.json()["session_id"]
    dashboard_token = queued.json()["dashboard_token"]
    state = remote_access.remote_session_manager.get_session(session_id)
    assert state is not None

    with client.websocket_connect(
        f"/remote-access/sessions/{session_id}/dashboard?channel=input&token={dashboard_token}"
    ) as input_dashboard_ws:
        assert input_dashboard_ws.receive_json()["type"] == "input_channel_ready"
        input_dashboard_ws.send_json({
            "type": "keydown",
            "event_id": "lost-keydown-1",
            "key": "Control",
            "code": "ControlLeft",
        })
        failure = input_dashboard_ws.receive_json()
        assert failure["type"] == "input_error"
        assert failure["event_id"] == "lost-keydown-1"
        assert state.pending_input_messages == deque()
