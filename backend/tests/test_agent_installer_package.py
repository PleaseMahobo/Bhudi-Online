from __future__ import annotations

import json
import struct

import pytest

from app.api.v1.endpoints.agent_installer import _MAGIC, _customer_package


def test_customer_package_appends_portal_bootstrap_footer() -> None:
    base = b"MZ" + (b"generic-installer-base" * 100)
    package = _customer_package(
        base,
        server_url="https://bhudi-online-production.up.railway.app",
        token="t" * 48,
        tenant_id="tenant-123",
    )

    assert package.startswith(base)
    assert package.endswith(_MAGIC)
    length = struct.unpack("<Q", package[-len(_MAGIC) - 8 : -len(_MAGIC)])[0]
    payload = package[-len(_MAGIC) - 8 - length : -len(_MAGIC) - 8]
    bootstrap = json.loads(payload)

    assert bootstrap["server_url"] == "https://bhudi-online-production.up.railway.app"
    assert bootstrap["enrollment_token"] == "t" * 48
    assert bootstrap["tenant_id"] == "tenant-123"
    assert bootstrap["reusable"] is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"server_url": "", "token": "t" * 48, "tenant_id": "tenant-123"},
        {"server_url": "https://api.example.test", "token": "", "tenant_id": "tenant-123"},
        {"server_url": "https://api.example.test", "token": "t" * 48, "tenant_id": ""},
    ],
)
def test_customer_package_rejects_incomplete_customer_binding(kwargs: dict[str, str]) -> None:
    with pytest.raises((ValueError, TypeError)):
        _customer_package(b"MZ" + (b"base" * 300), **kwargs)


def test_customer_package_rejects_already_bootstrapped_base() -> None:
    base = b"MZ" + (b"generic-installer-base" * 100) + _MAGIC
    with pytest.raises(ValueError, match="base failed validation"):
        _customer_package(
            base,
            server_url="https://api.example.test",
            token="t" * 48,
            tenant_id="tenant-123",
        )
