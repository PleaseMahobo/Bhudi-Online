from __future__ import annotations

from rmm_test_utils import build_agent_test_client


def test_software_deployment_uses_device_command_queue_and_records_result() -> None:
    client, enrollment_secret = build_agent_test_client()
    enrolled = client.post(
        "/runtime/enroll",
        json={
            "hostname": "software-target",
            "agent_version": "1.0.0",
            "platform": "windows",
            "enrollment_secret": enrollment_secret,
        },
    )
    assert enrolled.status_code == 200, enrolled.text
    identity = enrolled.json()
    agent_id = identity["agent_id"]
    agent_token = identity["agent_token"]
    headers = {"Authorization": f"Bearer {agent_token}"}

    package = client.post(
        "/software-deployment/packages",
        json={
            "name": "Contoso Agent",
            "version": "2.4.0",
            "package_type": "winget",
            "winget_id": "Contoso.Agent",
            "install_args": "--silent",
            "uninstall_args": "--silent",
            "requires_reboot": True,
        },
    )
    assert package.status_code == 201, package.text

    job = client.post(
        "/software-deployment/jobs",
        json={
            "package_id": package.json()["id"],
            "name": "Deploy Contoso Agent",
            "action": "install",
            "device_ids": [identity["agent_id"]],
        },
    )
    assert job.status_code == 201, job.text
    job_payload = job.json()
    assert job_payload["targets"][0]["agent_id"] == agent_id
    target_id = job_payload["targets"][0]["id"]

    pending = client.get(
        f"/runtime/agents/{agent_id}/commands/pending",
        headers=headers,
    )
    assert pending.status_code == 200, pending.text
    command = next(item for item in pending.json()["commands"] if item["command_type"] == "software.install")
    assert command["payload"]["target_id"] == target_id
    assert command["payload"]["package"]["winget_id"] == "Contoso.Agent"

    acknowledged = client.post(
        f"/runtime/agents/{agent_id}/commands/{command['command_id']}/ack",
        headers=headers,
        json={"status": "running"},
    )
    assert acknowledged.status_code == 200, acknowledged.text

    result = client.post(
        f"/runtime/agents/{agent_id}/commands/{command['command_id']}/result",
        headers=headers,
        json={"exit_code": 0, "stdout": "installed", "stderr": ""},
    )
    assert result.status_code == 200, result.text

    updated = client.get(f"/software-deployment/jobs/{job_payload['id']}")
    assert updated.status_code == 200, updated.text
    assert updated.json()["targets"][0]["status"] == "success"
    assert updated.json()["status"] == "completed"
