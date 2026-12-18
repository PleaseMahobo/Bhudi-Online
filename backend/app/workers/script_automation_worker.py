from __future__ import annotations

import logging
import uuid
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.database.session import SessionLocal
from app.models.agent import Agent
from app.models.agent_command import AgentCommand
from app.models.device import Device
from app.models.script import Script
from app.models.script_schedule import ScriptSchedule
from app.models.script_task import ScriptTask
from app.services.agent_dispatcher import AgentDispatcher

logger = logging.getLogger(__name__)


class ScriptAutomationWorker:
    """DB-backed scheduler and retry worker; safe to run on multiple API replicas."""

    interval_seconds = 5

    def __init__(self) -> None:
        self.running = False
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self.thread = threading.Thread(target=self.run, daemon=True, name="BhudiScriptAutomation")
        self.thread.start()
        logger.info("Script automation scheduler started")

    def stop(self) -> None:
        self.running = False
        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=5)

    def run(self) -> None:
        while self.running:
            try:
                self.process_due()
            except Exception:
                logger.exception("Script automation scheduler cycle failed")
            time.sleep(self.interval_seconds)

    @staticmethod
    def _queue(db, script: Script, device: Device, *, requested_by, max_retries: int) -> ScriptTask:
        agent = db.scalar(select(Agent).where(
            Agent.device_id == device.id, Agent.tenant_id == device.tenant_id
        ))
        if agent is None:
            raise ValueError("Device has no canonical Agent")
        AgentDispatcher(db)._require_canonical_agent(agent.id)
        command = AgentCommand(
            id=uuid.uuid4(),
            agent_id=agent.id,
            issued_by=requested_by,
            command_type="remote_script",
            payload={
                "script": script.content, "interpreter": script.shell,
                "timeout_seconds": 300, "script_name": script.name,
            },
            priority=90,
            timeout_seconds=300,
            max_retries=0,
        )
        db.add(command)
        db.flush()
        task = ScriptTask(
            script_id=script.id, device_id=device.id, tenant_id=device.tenant_id,
            status="queued", parameters={"script_name": script.name, "interpreter": script.shell},
            agent_command_id=command.id, requested_by=requested_by,
            attempt_count=1, max_retries=max_retries,
        )
        db.add(task)
        return task

    def process_due(self) -> None:
        db = SessionLocal()
        now_utc = datetime.now(timezone.utc)
        is_sqlite = db.bind is not None and db.bind.dialect.name == "sqlite"
        now = now_utc.replace(tzinfo=None) if is_sqlite else now_utc
        try:
            # PostgreSQL uses row locks so multiple API replicas cannot dispatch
            # the same schedule. SQLite's DateTime timezone handling differs, so
            # the lightweight test backend filters its bounded candidate set in Python.
            schedule_query = (
                select(ScriptSchedule)
                .where(ScriptSchedule.enabled.is_(True))
                .order_by(ScriptSchedule.next_run_at.asc())
                .limit(25)
            )
            if not is_sqlite:
                schedule_query = schedule_query.where(ScriptSchedule.next_run_at <= now_utc)
                schedule_query = schedule_query.with_for_update(skip_locked=True)
            due_candidates = db.scalars(schedule_query).all()
            due = [
                row for row in due_candidates
                if row.next_run_at is not None
                and (
                    row.next_run_at.replace(tzinfo=timezone.utc)
                    if row.next_run_at.tzinfo is None else row.next_run_at
                ) <= now_utc
            ]
            for schedule in due:
                script = db.scalar(select(Script).where(
                    Script.id == schedule.script_id,
                    Script.tenant_id == schedule.tenant_id,
                    Script.is_active.is_(True),
                ))
                if script is None:
                    schedule.enabled = False
                    continue
                for raw_id in schedule.target_device_ids or []:
                    try:
                        device_uuid = uuid.UUID(str(raw_id))
                        device = db.scalar(select(Device).where(
                            Device.id == device_uuid, Device.tenant_id == schedule.tenant_id
                        ))
                        if device is None:
                            logger.warning("Scheduled script target missing schedule=%s device=%s", schedule.id, raw_id)
                            continue
                        self._queue(db, script, device, requested_by=schedule.created_by,
                                    max_retries=schedule.max_retries)
                    except Exception:
                        logger.exception("Could not dispatch scheduled script schedule=%s device=%s", schedule.id, raw_id)
                schedule.last_run_at = now
                if schedule.interval_seconds:
                    schedule.next_run_at = now + timedelta(seconds=schedule.interval_seconds)
                else:
                    schedule.enabled = False

            # Retry failed tasks with bounded exponential backoff.
            retry_tasks = db.scalars(
                select(ScriptTask)
                .where(
                    ScriptTask.status == "retry_wait",
                    ScriptTask.next_retry_at.is_not(None),
                    ScriptTask.next_retry_at <= now,
                )
                .order_by(ScriptTask.next_retry_at.asc())
                .limit(50)
                .with_for_update(skip_locked=True)
            ).all()
            for task in retry_tasks:
                script = db.get(Script, str(task.script_id))
                try:
                    retry_device_id = uuid.UUID(str(task.device_id))
                    retry_tenant_id = uuid.UUID(str(task.tenant_id))
                except (TypeError, ValueError, AttributeError):
                    retry_device_id = None
                    retry_tenant_id = None
                device = db.scalar(select(Device).where(
                    Device.id == retry_device_id, Device.tenant_id == retry_tenant_id
                )) if retry_device_id and retry_tenant_id else None
                if script is None:
                    task.status = "failed"
                    task.error_output = (task.error_output or "") + "\nRetry cancelled: saved script no longer exists."
                    task.next_retry_at = None
                    continue
                if not script.is_active:
                    task.status = "failed"
                    task.error_output = (task.error_output or "") + "\nRetry cancelled: saved script is inactive."
                    task.next_retry_at = None
                    continue
                if device is None:
                    task.status = "failed"
                    task.error_output = (task.error_output or "") + "\nRetry cancelled: canonical target Device is unavailable in this tenant."
                    task.next_retry_at = None
                    continue
                try:
                    agent = db.scalar(select(Agent).where(
                        Agent.device_id == device.id, Agent.tenant_id == device.tenant_id
                    ))
                    if agent is None:
                        raise ValueError("Device has no canonical Agent")
                    AgentDispatcher(db)._require_canonical_agent(agent.id)
                    command = AgentCommand(
                        id=uuid.uuid4(),
                        agent_id=agent.id, issued_by=task.requested_by,
                        command_type="remote_script",
                        payload={
                            "script": script.content, "interpreter": script.shell,
                            "timeout_seconds": 300, "script_name": script.name,
                        },
                        priority=90, timeout_seconds=300, max_retries=0,
                    )
                    db.add(command)
                    db.flush()
                    task.agent_command_id = command.id
                    task.attempt_count += 1
                    task.status = "queued"
                    task.next_retry_at = None
                except Exception as exc:
                    task.status = "failed"
                    task.error_output = (task.error_output or "") + f"\nRetry dispatch failed: {exc}"
                    task.next_retry_at = None
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()


script_automation_worker = ScriptAutomationWorker()
