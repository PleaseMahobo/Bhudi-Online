"""Device metrics: in-memory ring buffer + optional Postgres persistence."""
from __future__ import annotations

import threading
import uuid
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

_lock = threading.Lock()
_SCHEMA_LOCK = threading.Lock()
_MEMORY: dict[str, deque[dict[str, Any]]] = defaultdict(lambda: deque(maxlen=720))
_TABLE_READY = False


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def record_heartbeat_metrics(
    *,
    agent_id: str,
    hostname: str | None = None,
    cpu_percent: float | None = None,
    memory_percent: float | None = None,
    disk_percent: float | None = None,
    temperature_c: float | None = None,
    smart_status: str | None = None,
    ip_address: str | None = None,
    status: str | None = None,
    health_score: float | None = None,
    missed_heartbeats: int | None = None,
    db_session=None,
) -> None:
    """Record one sample against the Agent's canonical Device identity."""
    if not agent_id or (
        cpu_percent is None
        and memory_percent is None
        and disk_percent is None
        and temperature_c is None
        and smart_status is None
    ):
        return

    # Resolve Device identity before recording anything. Agent IDs are runtime
    # identities and must not become a parallel inventory key.
    try:
        from app.database.session import SessionLocal
        from app.models.agent import Agent
        from app.models.device import Device
        from sqlalchemy import select

        session = db_session or (SessionLocal() if SessionLocal is not None else None)
        if session is None:
            return
        owns_session = session is not db_session
        try:
            resolved = session.execute(
                select(Device.id)
                .join(Agent, Agent.device_id == Device.id)
                .where(
                    Agent.id == uuid.UUID(str(agent_id)),
                    Agent.tenant_id == Device.tenant_id,
                )
            ).scalar_one_or_none()
            if resolved is None:
                return
            device_id = str(resolved)
        finally:
            if owns_session:
                session.close()
    except Exception:
        return

    ts = _utcnow()
    sample = {
        "agent_id": agent_id,
        "device_id": device_id,
        "hostname": hostname,
        "cpu_percent": cpu_percent,
        "memory_percent": memory_percent,
        "disk_percent": disk_percent,
        "temperature_c": temperature_c,
        "smart_status": smart_status,
        "health_score": health_score,
        "recorded_at": ts.isoformat(),
        "ts": ts,
    }
    with _lock:
        _MEMORY[device_id].append(sample)

    try:
        from app.core.prometheus_metrics import record_heartbeat as prom_heartbeat

        prom_heartbeat(
            status=status or "online",
            agent_id=agent_id,
            device_id=device_id,
            hostname=hostname,
            cpu=cpu_percent,
            memory=memory_percent,
            disk=disk_percent,
            temperature_c=temperature_c,
            health_score=health_score,
            missed_heartbeats=missed_heartbeats,
        )
    except Exception:
        pass

    try:
        _persist_db(
            agent_id=agent_id,
            hostname=hostname,
            cpu_percent=cpu_percent,
            memory_percent=memory_percent,
            disk_percent=disk_percent,
            temperature_c=temperature_c,
            smart_status=smart_status,
            ip_address=ip_address,
            status=status or "online",
            recorded_at=ts,
            db_session=db_session,
        )
    except Exception as exc:
        print(f"[metrics] db persist failed: {exc}")


def _ensure_table(conn) -> None:
    """Compatibility hook; production schema is owned by Alembic migrations.

    Do not run CREATE/ALTER/INDEX DDL from the heartbeat request path. Runtime
    DDL can acquire locks on hot tables and amplify heartbeat contention.
    """
    return


def _persist_db(
    *,
    agent_id: str,
    device_id: str,
    hostname: str | None,
    cpu_percent: float | None,
    memory_percent: float | None,
    disk_percent: float | None,
    temperature_c: float | None,
    smart_status: str | None,
    ip_address: str | None,
    status: str,
    recorded_at: datetime,
    db_session=None,
) -> None:
    from sqlalchemy import text
    from app.database.session import SessionLocal

    if db_session is not None:
        session = db_session
        owns_session = False
    else:
        if SessionLocal is None:
            return
        session = SessionLocal()
        owns_session = True

    try:
        device_uuid = uuid.UUID(str(device_id))
    except Exception:
        if owns_session:
            session.close()
        return

    try:
        _ensure_table(session.connection())
        session.execute(
            text(
                """
                INSERT INTO devices (id, hostname, ip, status, cpu, ram, disk, last_seen)
                VALUES (:id, :hostname, :ip, :status, :cpu, :ram, :disk, :last_seen)
                ON CONFLICT (id) DO UPDATE SET
                    hostname = COALESCE(EXCLUDED.hostname, devices.hostname),
                    ip = COALESCE(EXCLUDED.ip, devices.ip),
                    status = EXCLUDED.status,
                    cpu = COALESCE(EXCLUDED.cpu, devices.cpu),
                    ram = COALESCE(EXCLUDED.ram, devices.ram),
                    disk = COALESCE(EXCLUDED.disk, devices.disk),
                    last_seen = EXCLUDED.last_seen
                """
            ),
            {
                "id": str(device_uuid),
                "hostname": hostname,
                "ip": ip_address,
                "status": status,
                "cpu": int(cpu_percent) if cpu_percent is not None else None,
                "ram": int(memory_percent) if memory_percent is not None else None,
                "disk": int(disk_percent) if disk_percent is not None else None,
                "last_seen": recorded_at,
            },
        )
        session.execute(
            text(
                """
                INSERT INTO device_metrics (
                    id, device_id, cpu_usage, ram_usage, disk_usage,
                    temperature_c, smart_status, recorded_at
                )
                VALUES (
                    :id, :device_id, :cpu, :ram, :disk,
                    :temperature_c, :smart_status, :recorded_at
                )
                """
            ),
            {
                "id": str(uuid.uuid4()),
                "device_id": str(device_uuid),
                "cpu": Decimal(str(cpu_percent)) if cpu_percent is not None else None,
                "ram": Decimal(str(memory_percent)) if memory_percent is not None else None,
                "disk": Decimal(str(disk_percent)) if disk_percent is not None else None,
                "temperature_c": Decimal(str(temperature_c)) if temperature_c is not None else None,
                "smart_status": smart_status,
                "recorded_at": recorded_at,
            },
        )
        if owns_session:
            session.commit()
        else:
            session.flush()
    except Exception:
        session.rollback()
        raise
    finally:
        if owns_session:
            session.close()


def get_metrics(
    device_id: str,
    *,
    minutes: int = 60,
    limit: int = 500,
) -> list[dict[str, Any]]:
    minutes = max(5, min(int(minutes or 60), 60 * 24 * 7))
    limit = max(10, min(int(limit or 500), 5000))
    cutoff = _utcnow() - timedelta(minutes=minutes)
    rows: list[dict[str, Any]] = []

    with _lock:
        for s in list(_MEMORY.get(device_id, [])):
            ts = s.get("ts")
            if isinstance(ts, datetime) and ts < cutoff:
                continue
            rows.append(
                {
                    "device_id": device_id,
                    "cpu_percent": s.get("cpu_percent"),
                    "memory_percent": s.get("memory_percent"),
                    "disk_percent": s.get("disk_percent"),
                    "temperature_c": s.get("temperature_c"),
                    "smart_status": s.get("smart_status"),
                    "health_score": s.get("health_score"),
                    "recorded_at": s.get("recorded_at"),
                    "source": "memory",
                }
            )

    try:
        from sqlalchemy import text
        from app.database.session import SessionLocal

        if SessionLocal is not None:
            try:
                device_uuid = str(uuid.UUID(str(device_id)))
            except Exception:
                device_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"bhudi-agent:{device_id}"))

            session = SessionLocal()
            try:
                result = session.execute(
                    text(
                        """
                        SELECT cpu_usage, ram_usage, disk_usage,
                               temperature_c, smart_status, recorded_at
                        FROM device_metrics
                        WHERE device_id = :device_id
                          AND recorded_at >= :cutoff
                        ORDER BY recorded_at ASC
                        LIMIT :limit
                        """
                    ),
                    {"device_id": device_uuid, "cutoff": cutoff, "limit": limit},
                )
                for cpu, ram, disk, temp, smart, recorded_at in result:
                    ra = recorded_at.isoformat() if hasattr(recorded_at, "isoformat") else str(recorded_at)
                    rows.append(
                        {
                            "device_id": device_id,
                            "cpu_percent": float(cpu) if cpu is not None else None,
                            "memory_percent": float(ram) if ram is not None else None,
                            "disk_percent": float(disk) if disk is not None else None,
                            "temperature_c": float(temp) if temp is not None else None,
                            "smart_status": smart,
                            "recorded_at": ra,
                            "source": "db",
                        }
                    )
            finally:
                session.close()
    except Exception as exc:
        print(f"[metrics] db query failed: {exc}")

    by_ts: dict[str, dict[str, Any]] = {}
    for r in rows:
        key = str(r.get("recorded_at") or "")
        if key:
            by_ts[key] = r
    ordered = [by_ts[k] for k in sorted(by_ts.keys())]
    return ordered[-limit:] if len(ordered) > limit else ordered


def latest_for_agents(agent_ids: list[str] | None = None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    with _lock:
        ids = agent_ids or list(_MEMORY.keys())
        for aid in ids:
            buf = _MEMORY.get(aid)
            if not buf:
                continue
            s = buf[-1]
            out[aid] = {
                "cpu_percent": s.get("cpu_percent"),
                "memory_percent": s.get("memory_percent"),
                "disk_percent": s.get("disk_percent"),
                "temperature_c": s.get("temperature_c"),
                "smart_status": s.get("smart_status"),
                "health_score": s.get("health_score"),
                "recorded_at": s.get("recorded_at"),
            }
    return out
