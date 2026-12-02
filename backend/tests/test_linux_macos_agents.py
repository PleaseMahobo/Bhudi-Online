from __future__ import annotations

from rmm_test_utils import build_agent_test_client


def test_linux_and_macos_agents_are_classified_with_platform_metadata() -> None:
    for platform_name in ["linux", "darwin"]:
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
        payload = response.json()
        agent_id = payload["agent_id"]

        details = client.get(f"/runtime/agents/{agent_id}")
        assert details.status_code == 200
        assert details.json()["platform"] == platform_name

        metadata = client.get(f"/runtime/agents/{agent_id}/platform")
        assert metadata.status_code == 200
        assert metadata.json()["platform_family"] in {"linux", "macos"}
