from __future__ import annotations

from rmm_test_utils import build_agent_test_client


def test_linux_and_macos_commands_use_platform_specific_defaults() -> None:
    for platform_name, expected_shell, expected_package_manager in [("linux", "/bin/bash", "apt"), ("darwin", "/bin/zsh", "brew")]:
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

        queue = client.post(
            f"/runtime/agents/{agent_id}/commands",
            json={"command": "install package", "shell": True},
        )
        assert queue.status_code == 200, queue.text
        command_id = queue.json()["command_id"]

        details = client.get(f"/runtime/agents/{agent_id}/commands/{command_id}")
        payload = details.json()
        assert payload["shell"] is True
        assert payload["execution_profile"]["default_shell"] == expected_shell
        assert payload["execution_profile"]["package_manager"] == expected_package_manager
