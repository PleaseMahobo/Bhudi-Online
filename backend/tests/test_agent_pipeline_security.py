from __future__ import annotations

from rmm_test_utils import build_agent_test_client


def test_agent_command_callbacks_reject_missing_or_invalid_tokens() -> None:
    client, secret = build_agent_test_client()

    identity_response = client.post(
        "/runtime/enroll",
        json={"hostname": "secure-agent", "platform": "linux", "enrollment_secret": secret},
    )
    assert identity_response.status_code == 200, identity_response.text
    identity = identity_response.json()
    agent_id = identity["agent_id"]
    command = client.post(f"/runtime/agents/{agent_id}/commands", json={"command": "echo secure"}).json()
    command_id = command["command_id"]

    assert client.get(f"/runtime/agents/{agent_id}/commands/pending").status_code == 401
    assert client.get(f"/runtime/agents/{agent_id}/commands/pending", params={"agent_token": "wrong"}).status_code == 401
    assert client.post(f"/runtime/agents/{agent_id}/commands/{command_id}/ack", json={"status": "running"}).status_code == 401
    assert client.post(f"/runtime/agents/{agent_id}/commands/{command_id}/result", json={"exit_code": 0}).status_code == 401


def test_agent_auth_does_not_enumerate_agent_ids() -> None:
    client, secret = build_agent_test_client()
    identity_response = client.post(
        "/runtime/enroll",
        json={"hostname": "enumeration-test", "platform": "linux", "enrollment_secret": secret},
    )
    assert identity_response.status_code == 200, identity_response.text
    agent_id = identity_response.json()["agent_id"]
    wrong_token = "definitely-not-the-agent-token"
    unknown_agent_id = "00000000-0000-0000-0000-000000000000"

    known_invalid = client.get(
        f"/runtime/agents/{agent_id}/commands/pending",
        params={"agent_token": wrong_token},
    )
    unknown_invalid = client.get(
        f"/runtime/agents/{unknown_agent_id}/commands/pending",
        params={"agent_token": wrong_token},
    )

    assert known_invalid.status_code == 401
    assert unknown_invalid.status_code == 401
    assert known_invalid.json()["detail"] == unknown_invalid.json()["detail"] == "Invalid agent credentials"

    known_result_invalid = client.post(
        f"/runtime/agents/{agent_id}/commands/nonexistent/result",
        params={"agent_token": wrong_token},
        json={"exit_code": 0},
    )
    unknown_result_invalid = client.post(
        f"/runtime/agents/{unknown_agent_id}/commands/nonexistent/result",
        params={"agent_token": wrong_token},
        json={"exit_code": 0},
    )

    assert known_result_invalid.status_code == 401
    assert unknown_result_invalid.status_code == 401
    assert known_result_invalid.json()["detail"] == unknown_result_invalid.json()["detail"] == "Invalid agent credentials"
