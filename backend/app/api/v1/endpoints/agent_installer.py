"""Tenant-bound agent installer downloads.

The release artifact is a generic executable base. Customer enrollment data is
appended only after the authenticated portal request has passed entitlement
checks. Never redirect a Windows installer request to the generic release file.
"""
from __future__ import annotations

import json
import logging
import os
import struct
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.core.dependencies import current_tenant_user
from app.database.session import get_db
from app.services.agent_enrollment_service import AgentEnrollmentService
from app.services.entitlement_service import EntitlementService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/agents", tags=["Agent Installer"])

_RELEASE_BASE = (
    os.getenv("BHUDI_AGENT_RELEASE_BASE")
    or "https://github.com/PleaseMahobo/Bhudi-Online/releases/download/agent-native-latest"
).rstrip("/")
_BASE_SETUP = f"{_RELEASE_BASE}/BhudiAgent-Setup-BASE.exe"
_MAGIC = b"BHUDI_BOOTSTRAP_V1"
_ASSETS: dict[str, str] = {
    "agent": "bhudi-agent.exe",
    "support": "bhudi-support.exe",
    "windows": "bhudi-agent-windows-amd64.exe",
}


def _server_url() -> str:
    return (
        os.getenv("BHUDI_PUBLIC_API_URL")
        or "https://bhudi-online-production.up.railway.app"
    ).rstrip("/")


def _customer_package(base: bytes, *, server_url: str, token: str, tenant_id: str) -> bytes:
    if len(base) < 1024 or base.endswith(_MAGIC):
        raise ValueError("release installer base failed validation")
    if not server_url.strip() or not token.strip() or not tenant_id.strip():
        raise ValueError("customer bootstrap is missing server URL, enrollment token, or tenant ID")
    payload = json.dumps(
        {
            "server_url": server_url,
            "enrollment_token": token,
            "tenant_id": tenant_id,
            "reusable": True,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    if not payload or len(payload) > 1024 * 1024:
        raise ValueError("customer bootstrap payload size is invalid")
    return base + payload + struct.pack("<Q", len(payload)) + _MAGIC


@router.get("/installer/info")
def installer_info(
    db: Session = Depends(get_db),
    user=Depends(current_tenant_user),
) -> dict[str, Any]:
    """Return non-secret installer metadata; never mint or expose a token here."""
    tenant_id = getattr(user, "tenant_id", None)
    if tenant_id is None:
        raise HTTPException(status_code=403, detail="No tenant context")
    EntitlementService(db).require_download_allowed(tenant_id, user=user)
    return {
        "version": os.getenv("BHUDI_AGENT_VERSION", "2.2.15"),
        "release_tag": "agent-native-latest",
        "server_url": _server_url(),
        "downloads": {
            "setup_exe": "/api/agent/download?os=exe",
            "agent_exe": f"{_RELEASE_BASE}/bhudi-agent.exe",
            "support_exe": f"{_RELEASE_BASE}/bhudi-support.exe",
        },
        "notes": [
            "Use the authenticated portal Windows EXE download to create a tenant-bound installer.",
            "Do not distribute the generic BASE executable directly.",
            "Windows MSI is not offered until it supports the customer bootstrap contract.",
        ],
    }


@router.get("/installer/download")
def download_installer(
    kind: str = Query("setup", description="setup | agent | support | windows"),
    mode: str = Query("redirect", description="redirect | proxy"),
    db: Session = Depends(get_db),
    user=Depends(current_tenant_user),
):
    """Download a customer-bound Windows installer or a non-installer binary."""
    tenant_id = getattr(user, "tenant_id", None)
    if tenant_id is None:
        raise HTTPException(status_code=403, detail="No tenant context")
    EntitlementService(db).require_download_allowed(tenant_id, user=user)

    if kind == "msi":
        raise HTTPException(
            status_code=400,
            detail="Customer-bound Windows installation currently requires the portal EXE installer.",
        )

    if kind == "setup":
        try:
            raw_token, _record = AgentEnrollmentService(db).create(tenant_id)
            async_client_timeout = httpx.Timeout(120.0)
            with httpx.Client(timeout=async_client_timeout, follow_redirects=True) as client:
                upstream = client.get(_BASE_SETUP)
            if upstream.status_code != 200:
                raise HTTPException(status_code=503, detail="Published installer base package is unavailable")
            package = _customer_package(
                upstream.content,
                server_url=_server_url(),
                token=raw_token,
                tenant_id=str(tenant_id),
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("customer installer generation failed for tenant=%s", tenant_id)
            raise HTTPException(status_code=502, detail="Unable to generate customer installer") from exc

        return Response(
            content=package,
            media_type="application/vnd.microsoft.portable-executable",
            headers={
                "Content-Disposition": 'attachment; filename="BhudiAgent-Setup.exe"',
                "Cache-Control": "private, no-store, no-cache, max-age=0, must-revalidate",
                "Pragma": "no-cache",
                "X-Bhudi-Installer": "customer-multi-use",
                "X-Bhudi-Agent-Version": os.getenv("BHUDI_AGENT_VERSION", "2.2.15"),
            },
        )

    asset = _ASSETS.get(kind)
    if asset is None:
        raise HTTPException(status_code=400, detail=f"Unknown installer kind: {kind}")
    url = f"{_RELEASE_BASE}/{asset}"
    if mode == "redirect":
        return RedirectResponse(url=url, status_code=status.HTTP_302_FOUND)
    try:
        with httpx.Client(timeout=120.0, follow_redirects=True) as client:
            upstream = client.get(url)
        if upstream.status_code != 200:
            raise HTTPException(status_code=502, detail=f"Upstream release returned HTTP {upstream.status_code}")
        return Response(
            content=upstream.content,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{asset}"',
                "Cache-Control": "private, no-store",
            },
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("agent binary download failed kind=%s", kind)
        raise HTTPException(status_code=502, detail="Agent binary download failed") from exc
