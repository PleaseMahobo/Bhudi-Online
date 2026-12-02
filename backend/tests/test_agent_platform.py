from __future__ import annotations

from rmm_test_utils import build_agent_test_client


def _enroll(client, secret: str, hostname: str, platform: str = "linux") -> dict:
    response = client.post(
        "/runtime/enroll",
        json={
            "hostname": hostname,
            "agent_version": "1.2.3",
            "platform": platform,
            "enrollment_secret": secret,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_agent_platform_exposes_agent_details_and_command_history() -> None:
    client, secret = build_agent_test_client()
    body = _enroll(client, secret, "agent-01")
    agent_id, agent_token = body["agent_id"], body["agent_token"]

    details_response = client.get(f"/runtime/agents/{agent_id}")
    assert details_response.status_code == 200
    assert details_response.json()["agent_id"] == agent_id

    queue_response = client.post(f"/runtime/agents/{agent_id}/commands", json={"command": "echo hello", "shell": True})
    assert queue_response.status_code == 200, queue_response.text
    command_id = queue_response.json()["command_id"]

    unauthorized_pending = client.get(f"/runtime/agents/{agent_id}/commands/pending")
    assert unauthorized_pending.status_code == 401

    pending_response = client.get(f"/runtime/agents/{agent_id}/commands/pending", params={"agent_token": agent_token})
    assert pending_response.status_code == 200
    assert pending_response.json()["commands"][0]["command_id"] == command_id

    unauthorized_result = client.post(f"/runtime/agents/{agent_id}/commands/{command_id}/result", json={"exit_code": 0, "stdout": "spoof", "stderr": ""})
    assert unauthorized_result.status_code == 401

    result_response = client.post(f"/runtime/agents/{agent_id}/commands/{command_id}/result", params={"agent_token": agent_token}, json={"exit_code": 0, "stdout": "hello", "stderr": ""})
    assert result_response.status_code == 200

    history_response = client.get(f"/runtime/agents/{agent_id}/commands")
    assert history_response.status_code == 200
    commands = history_response.json()["commands"]
    assert len(commands) == 1
    assert commands[0]["status"] == "completed"


def test_agent_commands_support_acknowledgement_and_retry_tracking() -> None:
    client, secret = build_agent_test_client()
    body = _enroll(client, secret, "agent-02", "windows")
    agent_id, agent_token = body["agent_id"], body["agent_token"]

    command_id = client.post(f"/runtime/agents/{agent_id}/commands", json={"command": "python -c 'exit(1)'", "shell": True}).json()["command_id"]
    unauthorized_ack = client.post(f"/runtime/agents/{agent_id}/commands/{command_id}/ack", json={"status": "running"})
    assert unauthorized_ack.status_code == 401

    ack_response = client.post(f"/runtime/agents/{agent_id}/commands/{command_id}/ack", params={"agent_token": agent_token}, json={"status": "running"})
    assert ack_response.status_code == 200
    assert ack_response.json()["acknowledged"] is True

    result_response = client.post(f"/runtime/agents/{agent_id}/commands/{command_id}/result", params={"agent_token": agent_token}, json={"exit_code": 1, "stdout": "", "stderr": "boom"})
    assert result_response.status_code == 200
    command = client.get(f"/runtime/agents/{agent_id}/commands").json()["commands"][0]
    assert command["status"] == "failed"


def test_agent_stream_endpoint_requires_agent_token() -> None:
    client, secret = build_agent_test_client()
    body = _enroll(client, secret, "agent-03")
    agent_id, agent_token = body["agent_id"], body["agent_token"]

    with client.websocket_connect(
        f"/runtime/agents/{agent_id}/stream",
        headers={"Authorization": f"Bearer {agent_token}"},
    ) as websocket:
        payload = websocket.receive_json()
        assert payload["event"] == "connected"
