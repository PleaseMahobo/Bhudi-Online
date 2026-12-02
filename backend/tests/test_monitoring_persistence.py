from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.v1.endpoints import monitoring
from app.core.bootstrap import _bootstrap_metadata_for_engine
from app.database.session import get_db
from app.core.dependencies import current_tenant_user
from types import SimpleNamespace
from uuid import UUID
from app.models.device_management import MaintenanceWindow
from app.models.monitoring import MonitoringAlert, MonitoringCheck

TEST_TENANT_ID = UUID("00000000-0000-4000-8000-000000000001")


def _test_app():
    engine = create_engine("sqlite:///:memory:", future=True, connect_args={"check_same_thread": False}, poolclass=StaticPool)
    TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    _bootstrap_metadata_for_engine().create_all(bind=engine)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app = FastAPI()
    app.include_router(monitoring.router, prefix="/monitoring")
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[current_tenant_user] = lambda: SimpleNamespace(tenant_id=TEST_TENANT_ID)
    return app, TestingSessionLocal


def test_monitoring_checks_and_alerts_are_persisted() -> None:
    app, TestingSessionLocal = _test_app()
    client = TestClient(app)
    response = client.post("/monitoring/ping", json={"target": "example.com"})
    assert response.status_code == 200
    db = TestingSessionLocal()
    checks = db.query(MonitoringCheck).all()
    alerts = db.query(MonitoringAlert).all()
    db.close()
    assert len(checks) >= 1
    assert all(c.tenant_id == TEST_TENANT_ID for c in checks)
    assert len(alerts) == 0


def test_alert_engine_supports_threshold_state_anomaly_and_correlation() -> None:
    app, _ = _test_app()
    client = TestClient(app)
    common = {
        "provider": "infrastructure",
        "check_type": "cpu",
        "target": "server-01",
        "metric_name": "cpu_percent",
        "warning_threshold": 70,
        "critical_threshold": 90,
        "anomaly_tolerance": 20,
        "correlation_key": "site-a/core",
        "escalation_policy": {"levels": [{"repeat_count": 2, "severity": "critical"}]},
        "tenant_id": str(TEST_TENANT_ID),
    }
    baseline_response = client.post(
        "/monitoring/alerts/evaluate",
        json={**common, "metric_value": 22, "state_value": "up"},
    )
    assert baseline_response.status_code == 200
    assert baseline_response.json()["alert_count"] == 0

    triggered_response = client.post(
        "/monitoring/alerts/evaluate",
        json={**common, "metric_value": 96, "state_value": "down"},
    )
    assert triggered_response.status_code == 200
    payload = triggered_response.json()
    assert payload["status"] == "critical"
    assert payload["alert_count"] == 3
    alert_types = {alert["alert_type"] for alert in payload["alerts"]}
    assert {"threshold", "state_change", "anomaly"}.issubset(alert_types)
    assert any(alert["correlated_count"] >= 1 for alert in payload["alerts"])
    assert any(alert["escalation_level"] >= 1 for alert in payload["alerts"])


def test_alert_engine_supports_ai_and_maintenance_suppression() -> None:
    app, TestingSessionLocal = _test_app()
    now = datetime.now(timezone.utc)
    db = TestingSessionLocal()
    db.add(
        MaintenanceWindow(
            name="patch-window",
            start=(now - timedelta(minutes=5)).isoformat(),
            end=(now + timedelta(minutes=5)).isoformat(),
        )
    )
    db.commit()
    db.close()
    client = TestClient(app)
    base = {
        "provider": "website",
        "check_type": "latency",
        "target": "https://example.com",
        "metric_name": "latency_ms",
        "warning_threshold": 300,
        "critical_threshold": 450,
        "ai_suppression_enabled": True,
        "correlation_key": "web/example",
        "tenant_id": str(TEST_TENANT_ID),
    }

    first_response = client.post(
        "/monitoring/alerts/evaluate",
        json={**base, "metric_value": 480},
    )
    assert first_response.status_code == 200
    assert first_response.json()["alerts"][0]["suppressed"] is False

    suppressed_response = client.post(
        "/monitoring/alerts/evaluate",
        json={**base, "metric_value": 490},
    )
    assert suppressed_response.status_code == 200
    suppressed_alert = suppressed_response.json()["alerts"][0]
    assert suppressed_alert["suppressed"] is True
    assert suppressed_alert["suppression_reason"] == "ai_similarity_suppression"

    maintenance_response = client.post(
        "/monitoring/alerts/evaluate",
        json={
            "provider": "infrastructure",
            "check_type": "disk",
            "target": "server-02",
            "metric_name": "disk_percent",
            "metric_value": 95,
            "warning_threshold": 80,
            "critical_threshold": 90,
            "maintenance_window_name": "patch-window",
            "tenant_id": str(TEST_TENANT_ID),
        },
    )
    assert maintenance_response.status_code == 200
    maintenance_alert = maintenance_response.json()["alerts"][0]
    assert maintenance_alert["suppressed"] is True
    assert maintenance_alert["suppression_reason"] == "maintenance_window_active"
