from __future__ import annotations

from rmm_test_utils import build_agent_test_client


def test_common_package_tasks_translate_to_os_specific_commands() -> None:
    cases = [
        ("linux", "install nginx", "sudo apt-get update && sudo apt-get install -y nginx"),
        ("linux", "update nginx", "sudo apt-get update && sudo apt-get install -y nginx"),
        ("linux", "uninstall nginx", "sudo apt-get remove -y nginx"),
        ("darwin", "install nginx", "brew update && brew install nginx"),
        ("darwin", "update nginx", "brew update && brew upgrade nginx"),
        ("darwin", "uninstall nginx", "brew uninstall nginx"),
    ]
    for platform_name, raw_command, expected in cases:
        client, secret = build_agent_test_client()
        response = client.post(
            "/runtime/enroll",
            json={
                "hostname": f"{platform_name}-agent",
                "agent_version": "1.0.0",
                "platform": platform_name,
                "enrollment_secret": secret,
            },
        )
        assert response.status_code == 200, response.text
        agent_id = response.json()["agent_id"]
        queue = client.post(f"/runtime/agents/{agent_id}/commands", json={"command": raw_command, "shell": True})
        assert queue.status_code == 200, queue.text
        command_id = queue.json()["command_id"]
        details = client.get(f"/runtime/agents/{agent_id}/commands/{command_id}")
        assert details.status_code == 200
        assert details.json()["execution_profile"]["translated_command"] == expected
