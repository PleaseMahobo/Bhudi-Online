from __future__ import annotations

import uuid
from contextlib import contextmanager

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.endpoints import remote_access
from app.core import bootstrap
from app.database.session import get_db
from app.core.dependencies import get_current_user
from app.core.jwt import create_access_token
from app.core.access_tiers import require_mfa_for_actions
from app.models.user import User
from app.models.agent import Agent
from app.models.device import Device
from app.models.tenant import Tenant


TEST_AGENT_ID = "33333333-3333-4333-8333-33333333333c"
TEST_AGENT_TOKEN = "stream-test-agent-token"


@contextmanager
def _build_client():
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
    test_user = User(
        id=uuid.uuid4(),
        email="stream-test@example.com",
        password_hash="test-password-hash",
        active=True,
        mfa_enabled=True,
        tenant_id=tenant_id,
    )
    session = session_factory()
    session.add(Tenant(id=tenant_id, name="Remote streaming tenant"))
    session.add(
        Device(
            id=device_id,
            tenant_id=tenant_id,
            hostname="stream-agent-01",
            status="online",
        )
    )
    session.add(
        Agent(
            id=uuid.UUID(TEST_AGENT_ID),
            device_id=device_id,
            tenant_id=tenant_id,
            hostname="stream-agent-01",
            platform="windows",
            enrollment_token=TEST_AGENT_TOKEN,
            approved=True,
            trusted=True,
            registration_state="approved",
            enabled=True,
            revoked=False,
            quarantined=False,
            command_timeout=300,
        )
    )
    session.add(test_user)
    session.commit()
    session.close()

    def override_get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(remote_access.router)
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: test_user
    app.dependency_overrides[require_mfa_for_actions] = lambda: test_user
    # Keep simultaneous dashboard/agent WebSockets on the same AnyIO portal.
    # Separate TestClient portals can deadlock cross-WebSocket relays in tests.
    with TestClient(app) as client:
        client.cookies.set("access_token", create_access_token(subject=str(test_user.id)))
        yield client


def test_terminal_session_relays_dashboard_input_and_agent_output(monkeypatch) -> None:
    closed_sessions: list[Session] = []
    original_close = Session.close

    def tracking_close(db: Session) -> None:
        closed_sessions.append(db)
        original_close(db)

    monkeypatch.setattr(Session, "close", tracking_close)
    with _build_client() as client:
        queue_response = client.post(
            "/remote-access/terminal",
            json={
                "agent_id": TEST_AGENT_ID,
                "shell": "powershell",
                "interactive": True,
            },
        )
        assert queue_response.status_code == 201
        payload = queue_response.json()
        session_id = payload["session_id"]
        closes_before_streams = len(closed_sessions)

        with client.websocket_connect(f"/remote-access/sessions/{session_id}/dashboard") as dashboard_ws:
            assert len(closed_sessions) > closes_before_streams
            closes_after_dashboard_auth = len(closed_sessions)
            initial = dashboard_ws.receive_json()
            assert initial["type"] == "session_state"

            with client.websocket_connect(
                f"/remote-access/sessions/{session_id}/agent/{TEST_AGENT_ID}",
                headers={"Authorization": f"Bearer {TEST_AGENT_TOKEN}"},
            ) as agent_ws:
                assert len(closed_sessions) > closes_after_dashboard_auth
                attached = agent_ws.receive_json()
                assert attached["type"] == "session_attached"

                connected = dashboard_ws.receive_json()
                assert connected["type"] == "agent_connected"

                # Verify the legacy portal payload is normalized for the native agent.
                dashboard_ws.send_json({"type": "terminal_input", "data": "whoami\n"})
                agent_message = agent_ws.receive_json()
                assert agent_message["type"] == "dashboard_message"
                assert agent_message["payload"]["type"] == "command"
                assert agent_message["payload"]["command"] == "whoami"

                # Verify the current command envelope also reaches the agent.
                dashboard_ws.send_json({"type": "command", "command": "hostname"})
                agent_command = agent_ws.receive_json()
                assert agent_command["type"] == "dashboard_message"
                assert agent_command["payload"]["type"] == "command"
                assert agent_command["payload"]["command"] == "hostname"
                agent_ws.send_json({"type": "output", "session_id": session_id, "stream": "stdout", "data": "bhudi-operator"})
                output = dashboard_ws.receive_json()
                assert output["type"] == "output"
                assert output["data"] == "bhudi-operator"

        session_response = client.get(f"/remote-access/sessions/{session_id}")
        assert session_response.status_code == 200
        session_payload = session_response.json()
        assert session_payload["session_type"] == "terminal"
        assert session_payload["transcript_length"] >= 1


def test_desktop_session_relays_control_events_and_close() -> None:
    with _build_client() as client:
        queue_response = client.post(
            "/remote-access/desktop",
            json={
                "agent_id": TEST_AGENT_ID,
                "session_mode": "control",
                "display_protocol": "rdp",
            },
        )
        assert queue_response.status_code == 201
        payload = queue_response.json()
        session_id = payload["session_id"]

        with client.websocket_connect(f"/remote-access/sessions/{session_id}/dashboard") as dashboard_ws:
            dashboard_ws.receive_json()
            with client.websocket_connect(
                f"/remote-access/sessions/{session_id}/agent/{TEST_AGENT_ID}",
                headers={"Authorization": f"Bearer {TEST_AGENT_TOKEN}"},
            ) as agent_ws:
                agent_ws.receive_json()
                dashboard_ws.receive_json()

                dashboard_ws.send_json({"type": "pointer", "x": 100, "y": 50, "buttons": 1})
                control_message = agent_ws.receive_json()
                assert control_message["type"] == "dashboard_message"
                assert control_message["payload"]["type"] == "pointer"

                agent_ws.send_json({"type": "desktop_event_ack", "session_id": session_id, "event": "pointer", "payload": {"x": 100, "y": 50}})
                acknowledged = dashboard_ws.receive_json()
                assert acknowledged["type"] == "desktop_event_ack"
                assert acknowledged["event"] == "pointer"

        close_response = client.post(f"/remote-access/sessions/{session_id}/close")
        assert close_response.status_code == 200
        assert close_response.json()["status"] == "closed"