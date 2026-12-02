from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, ForeignKeyConstraint, Index, Integer, Text, Uuid, func  # pyright: ignore[reportMissingImports]
from sqlalchemy.orm import Mapped, mapped_column, relationship  # pyright: ignore[reportMissingImports]

from app.models.base import Base
from app.models.msp import Organization, Site

if TYPE_CHECKING:
    from .agent import Agent
    from .action import Action
    from .alert import Alert
    from .device_event import DeviceEvent
    from .device_heartbeat import DeviceHeartbeat
    from .device_metric import DeviceMetric
    from .tenant import Tenant
    from .msp import Organization, Site
    from .command import Command
    from .telemetry import Telemetry
    from .incident import Incident
    from .response_action import ResponseAction
    from .script_task import ScriptTask
    
class Device(Base):
    __tablename__ = "devices"

    __table_args__ = (
        Index("idx_devices_health", "health_score"),
        Index("idx_devices_last_seen", "last_seen"),
        Index("idx_devices_status", "status"),
        Index("idx_devices_tenant", "tenant_id"),
        ForeignKeyConstraint(["organization_id", "tenant_id"], ["organizations.id", "organizations.tenant_id"], name="fk_devices_org_tenant_consistent"),
        ForeignKeyConstraint(["site_id", "organization_id", "tenant_id"], ["sites.id", "sites.organization_id", "sites.tenant_id"], name="fk_devices_site_org_tenant_consistent"),
        CheckConstraint("organization_id IS NULL OR tenant_id IS NOT NULL", name="ck_devices_org_requires_tenant"),
        CheckConstraint("site_id IS NULL OR (organization_id IS NOT NULL AND tenant_id IS NOT NULL)", name="ck_devices_site_requires_org_tenant"),
    )

    hostname: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    ip: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    status: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        server_default="offline",
    )

    cpu: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    ram: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    disk: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )

    agent_version: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    last_seen: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
        server_default=func.now(),
    )

    created_at: Mapped[datetime | None] = mapped_column(
        DateTime,
        nullable=True,
        server_default=func.now(),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )

    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("tenants.id"),
        nullable=True,
    )

    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("organizations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    site_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("sites.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    agent_token: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    consecutive_misses: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        server_default="0",
    )

    health_score: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        server_default="100",
    )

    missed_heartbeats: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        server_default="0",
    )

    ip_address: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    os: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    version: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    tenant: Mapped["Tenant | None"] = relationship(
        back_populates="devices",
    )

    organization: Mapped["Organization | None"] = relationship(
        "Organization", foreign_keys=[organization_id]
    )
    site: Mapped["Site | None"] = relationship("Site", foreign_keys=[site_id])

    alerts: Mapped[list["Alert"]] = relationship(
        back_populates="device",
    )

    actions: Mapped[list["Action"]] = relationship(
        back_populates="device",
    )
    
    @property
    def commands(self) -> list["Command"]:
        if self.agent is None:
            return []
        return self.agent.commands

    events: Mapped[list["DeviceEvent"]] = relationship(
        back_populates="device",
        cascade="all, delete-orphan",
    )

    heartbeats: Mapped[list["DeviceHeartbeat"]] = relationship(
        back_populates="device",
        cascade="all, delete-orphan",
    )

    metrics: Mapped[list["DeviceMetric"]] = relationship(
        back_populates="device",
        cascade="all, delete-orphan",
    )
    
    telemetry: Mapped[list["Telemetry"]] = relationship(
        back_populates="device",
        cascade="all, delete-orphan",
    )
    
    incidents: Mapped[list["Incident"]] = relationship(
        "Incident",
        back_populates="device",
        cascade="all, delete-orphan",
    )
    
    response_actions: Mapped[list["ResponseAction"]] = relationship(
        "ResponseAction",
        back_populates="device",
        cascade="all, delete-orphan",
    )
    
    script_tasks: Mapped[list["ScriptTask"]] = relationship(
        back_populates="device",
        cascade="all, delete-orphan",
    )
    
    agent: Mapped["Agent | None"] = relationship(
        "Agent",
        back_populates="device",
        cascade="all, delete-orphan",
        single_parent=True,
        uselist=False,
    )

    def __repr__(self) -> str:
        return (
            f"<Device("
            f"id={self.id}, "
            f"hostname={self.hostname!r}, "
            f"status={self.status!r}"
            f")>"
        )