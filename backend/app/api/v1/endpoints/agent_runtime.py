"""Practical agent runtime API."""
from __future__ import annotations
import json, os, secrets, uuid
from datetime import datetime, timezone
from pathlib import Path as _Path
from typing import Any
from fastapi import APIRouter, Depends, Header, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from sqlalchemy.orm import Session
from app.core.access_tiers import require_mfa_for_actions
from app.core.dependencies import get_current_user
from app.database.session import get_db
from app.models.agent import Agent
from app.models.agent_command import AgentCommand
from app.models.device import Device
from app.models.user import User
from app.state import device_state
from app.services.remote_session_manager import remote_session_manager
from app.services.agent_dispatcher import AgentDispatcher
from app.services.device_access_service import DeviceAccessService
from app.services.agent_enrollment_service import AgentEnrollmentService
router = APIRouter(prefix="/runtime")
_agents: dict[str, dict[str, Any]] = {}
_commands: dict[str, list[dict[str, Any]]] = {}
_RUNTIME_STORE = _Path(os.environ.get("BHUDI_RUNTIME_STORE", "/tmp/bhudi_runtime_agents.json"))
def _persist_agents() -> None:
    try:
        _RUNTIME_STORE.parent.mkdir(parents=True, exist_ok=True); tmp = _RUNTIME_STORE.with_suffix(".tmp"); tmp.write_text(json.dumps({"agents": _agents}, default=str), encoding="utf-8"); tmp.replace(_RUNTIME_STORE)
    except Exception as exc: print(f"[runtime] persist failed: {exc}")
def _restore_agents() -> None:
    try:
        if not _RUNTIME_STORE.exists(): return
        data = json.loads(_RUNTIME_STORE.read_text(encoding="utf-8")); agents = data.get("agents") or {}
        if isinstance(agents, dict):
            _agents.update(agents)
            for agent_id in agents: _commands.setdefault(agent_id, [])
    except Exception as exc: print(f"[runtime] restore failed: {exc}")
_restore_agents()
class EnrollRequest(BaseModel):
    hostname: str
    agent_version: str = "1.0.0"
    platform: str | None = None
    machine_guid: str | None = None
    enrollment_secret: str | None = None
class EnrollResponse(BaseModel):
    agent_id: str; agent_token: str; heartbeat_interval: int = 30; poll_interval: int = 5
class HeartbeatRequest(BaseModel):
    agent_id: str; agent_token: str; status: str = "online"; cpu_percent: float | None = None; memory_percent: float | None = None; disk_percent: float | None = None; ip_address: str | None = None; hostname: str | None = None; temperature_c: float | None = None; smart_status: str | None = None; smart_details: dict[str, Any] | None = None
class CommandCreate(BaseModel):
    command: str; shell: bool = True
class CommandResult(BaseModel):
    exit_code: int = 0; stdout: str = ""; stderr: str = ""
class CommandAck(BaseModel): status: str = "running"
class RemoteDesktopBody(BaseModel):
    agent_id: str; session_mode: str = "control"; display_protocol: str = "native"; monitor_index: int = -1
class RemoteTerminalBody(BaseModel): agent_id: str; shell: str = "powershell"
def _platform_metadata(platform: str | None) -> dict[str, str]:
    normalized=(platform or "windows").strip().lower()
    if normalized in {"darwin","macos","mac"}: return {"platform_family":"macos","default_shell":"/bin/zsh","package_manager":"brew"}
    if normalized in {"linux","ubuntu","debian","rhel","centos","fedora"}: return {"platform_family":"linux","default_shell":"/bin/bash","package_manager":"apt"}
    return {"platform_family":"windows","default_shell":"powershell.exe","package_manager":"winget"}
def _translate_command(platform: str | None, command: str) -> str:
    normalized=" ".join(command.strip().lower().split()); platform=(platform or "windows").lower(); parts=normalized.split()
    if len(parts)==2 and parts[0] in {"install","update","uninstall"} and parts[1]=="nginx":
        action=parts[0]
        if platform=="linux": return {"install":"sudo apt-get update && sudo apt-get install -y nginx","update":"sudo apt-get update && sudo apt-get install -y nginx","uninstall":"sudo apt-get remove -y nginx"}[action]
        if platform in {"darwin","macos"}: return {"install":"brew update && brew install nginx","update":"brew update && brew upgrade nginx","uninstall":"brew uninstall nginx"}[action]
    return command
def _require_agent_token(agent_id: str, agent_token: str | None) -> dict[str, Any]:
    agent=_agents.get(agent_id); stored_token=agent.get("agent_token") if agent else None
    if not agent or not agent_token or not stored_token or not secrets.compare_digest(agent_token, stored_token): raise HTTPException(status_code=401, detail="Invalid agent credentials")
    return agent
def _sync_enterprise_agent(agent: dict[str, Any], db: Session) -> None:
    try:
        agent_id = uuid.UUID(str(agent["agent_id"]))
        row = db.get(Agent, agent_id)
        now = datetime.now(timezone.utc)
        tenant_id = uuid.UUID(str(agent["tenant_id"])) if agent.get("tenant_id") else None
        agent_version = str(agent.get("agent_version") or "1.0.0")
        hostname = str(agent.get("hostname") or agent_id)

        if row is None:
            row = Agent(
                id=agent_id,
                hostname=hostname,
                agent_version=agent_version,
                platform=agent.get("platform"),
                enrollment_token=agent.get("agent_token"),
                registration_state="approved",
                approved=True,
                trusted=True,
                tenant_id=tenant_id,
                status="online",
                enabled=True,
                registered_at=now,
                last_seen=now,
                last_heartbeat=now,
            )
            db.add(row)
        else:
            row.hostname = hostname
            row.agent_version = agent_version or row.agent_version
            row.platform = agent.get("platform") or row.platform
            if tenant_id and getattr(row, "tenant_id", None) is None:
                row.tenant_id = tenant_id
            row.enrollment_token = agent.get("agent_token") or row.enrollment_token
            row.status = "online"
            row.last_seen = now
            row.last_heartbeat = now
            row.enabled = True
            if row.registration_state == "pending":
                row.registration_state = "approved"
                row.approved = True
                row.trusted = True

        # Keep the legacy devices projection synchronized with the canonical
        # persistent Agent row. Runtime enrollment historically updated
        # public.agents but left public.devices.agent_version NULL, which made
        # the portal show a blank/unknown agent version. Prefer an explicit
        # Agent.device_id; for legacy runtime rows, the agent/device IDs are
        # intentionally identical, so use that identity only when the device
        # exists and belongs to the same tenant.
        projected_device = None
        device_id = getattr(row, "device_id", None)
        if device_id is not None:
            projected_device = db.get(Device, device_id)
        if projected_device is None:
            candidate = db.get(Device, agent_id)
            if candidate is not None and (
                tenant_id is None
                or getattr(candidate, "tenant_id", None) in (None, tenant_id)
            ):
                projected_device = candidate
                if getattr(row, "device_id", None) is None:
                    row.device_id = candidate.id

        if projected_device is not None:
            projected_device.agent_version = agent_version
            projected_device.version = agent_version
            projected_device.hostname = hostname
            projected_device.status = "online"
            projected_device.last_seen = now
            if agent.get("ip_address"):
                projected_device.ip_address = agent["ip_address"]
            if tenant_id and getattr(projected_device, "tenant_id", None) is None:
                projected_device.tenant_id = tenant_id

        db.commit()
    except Exception as exc:
        db.rollback()
        print(f"[runtime] enterprise agent sync skipped: {exc}")

@router.post("/enroll", response_model=EnrollResponse)
def enroll(req: EnrollRequest, db: Session=Depends(get_db)):
    tenant_id=None
    if req.enrollment_secret:
        persistent, token, tenant_id=AgentEnrollmentService(db).enroll_agent(enrollment_secret=req.enrollment_secret, hostname=req.hostname, agent_version=req.agent_version, platform=req.platform, machine_guid=req.machine_guid); agent_id=str(persistent.id)
    else: agent_id=str(uuid.uuid4()); token=str(uuid.uuid4())
    _agents[agent_id]={"agent_id":agent_id,"agent_token":token,"hostname":req.hostname,"agent_version":req.agent_version,"platform":req.platform,"platform_metadata":_platform_metadata(req.platform),"tenant_id":str(tenant_id) if tenant_id else None,"status":"online","registered_at":datetime.now(timezone.utc).isoformat(),"last_seen":datetime.now(timezone.utc).isoformat(),"cpu_percent":None,"memory_percent":None,"disk_percent":None,"ip_address":None,"temperature_c":None,"smart_status":None,"smart_details":None,"health_score":100,"commands_completed":0,"commands_failed":0}
    _commands[agent_id]=[]; device_state.register_device(agent_id); device_state.devices[agent_id]["hostname"]=req.hostname; device_state.devices[agent_id]["tenant_id"]=str(tenant_id) if tenant_id else None
    if not req.enrollment_secret: _sync_enterprise_agent(_agents[agent_id], db)
    _persist_agents(); return EnrollResponse(agent_id=agent_id, agent_token=token)
@router.post("/heartbeat")
def heartbeat(req: HeartbeatRequest, db: Session=Depends(get_db)):
    """Accept a heartbeat without running heavyweight DB work inline.

    Heartbeats are high-frequency and can overlap while an agent retries.  The
    previous path performed metrics persistence, health scoring, alert
    evaluation and enterprise/device synchronization inside the same request
    transaction.  A slow Supabase row lock could therefore hold a connection
    for 30-90 seconds and starve authentication.  Keep the hot path in memory
    and persist only the canonical agent/device projection in one short
    transaction.
    """
    agent=_require_agent_token(req.agent_id, req.agent_token)
    agent["status"]=req.status
    agent["last_seen"]=datetime.now(timezone.utc).isoformat()
    for field in ("cpu_percent","memory_percent","disk_percent","ip_address","hostname","temperature_c","smart_status"):
        value=getattr(req,field)
        if value is not None: agent[field]=value
    if req.smart_details is not None: agent["smart_details"]=req.smart_details
    device_state.heartbeat(req.agent_id, tenant_id=agent.get("tenant_id"))
    if req.agent_id in device_state.devices:
        if req.hostname: device_state.devices[req.agent_id]["hostname"]=req.hostname
        if req.ip_address: device_state.devices[req.agent_id]["ip_address"]=req.ip_address

    # One short persistence transaction.  Metrics/health are kept in memory
    # for the runtime APIs and must not block the authentication DB pool.
    try:
        _sync_enterprise_agent(agent, db)
    except Exception as exc:
        print(f"[runtime] heartbeat persistence skipped: {exc}")

    pending=sum(1 for c in _commands.get(req.agent_id,[]) if c.get("status") in ("pending","dispatched"))
    _persist_agents()
    return {"ok":True,"pending_commands":pending,"heartbeat_interval":30,"cpu_percent":agent.get("cpu_percent"),"memory_percent":agent.get("memory_percent"),"disk_percent":agent.get("disk_percent"),"temperature_c":agent.get("temperature_c"),"smart_status":agent.get("smart_status"),"health_score":agent.get("health_score"),"health_grade":None,"alerts_raised":0}
@router.get("/agents")
def list_runtime_agents(): return {"agents":list(_agents.values()),"count":len(_agents)}
@router.get("/agents/{agent_id}")
def agent_details(agent_id:str):
    agent=_agents.get(agent_id)
    if not agent: raise HTTPException(status_code=404,detail="Agent not found")
    return agent
@router.get("/agents/{agent_id}/platform")
def agent_platform(agent_id:str):
    agent=_agents.get(agent_id)
    if not agent: raise HTTPException(status_code=404,detail="Agent not found")
    return {"agent_id":agent_id,"platform":agent.get("platform"),**_platform_metadata(agent.get("platform"))}
@router.post("/agents/{agent_id}/commands")
def create_command(agent_id:str, body:CommandCreate, _user:User=Depends(require_mfa_for_actions)):
    agent=_agents.get(agent_id)
    if not agent: raise HTTPException(status_code=404,detail="Agent not found")
    command_id=str(uuid.uuid4()); profile=_platform_metadata(agent.get("platform")); cmd={"id":command_id,"command_id":command_id,"agent_id":agent_id,"command":body.command,"shell":body.shell,"status":"pending","retry_count":0,"execution_profile":{**profile,"platform":agent.get("platform"),"translated_command":_translate_command(agent.get("platform"),body.command)},"created_at":datetime.now(timezone.utc).isoformat()}; _commands.setdefault(agent_id,[]).append(cmd); _persist_agents(); return cmd
@router.get("/agents/{agent_id}/commands")
def command_history(agent_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    try:
        parsed_agent_id = uuid.UUID(agent_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Agent not found")
    DeviceAccessService(db).require_agent_access(user, parsed_agent_id)
    rows = db.query(AgentCommand).filter(
        AgentCommand.agent_id == parsed_agent_id,
        AgentCommand.command_type == "remote_script",
    ).order_by(AgentCommand.queued_at.desc()).limit(100).all()
    return {"commands": [{
        "id": str(row.id), "command_id": str(row.id), "agent_id": str(row.agent_id),
        "command_type": row.command_type, "status": row.status,
        "queued_at": row.queued_at.isoformat() if row.queued_at else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        "stdout": row.stdout, "stderr": row.stderr, "exit_code": row.exit_code,
        "result": row.result,
    } for row in rows]}
@router.get("/agents/{agent_id}/commands/pending")
def pending_commands(agent_id:str, agent_token:str|None=None, db:Session=Depends(get_db)):
    _require_agent_token(agent_id,agent_token); commands=[]
    try:
        dispatcher=AgentDispatcher(db); persistent=dispatcher.get_pending_commands(uuid.UUID(agent_id))
        for command in persistent:
            commands.append({"id":str(command.id),"command_id":str(command.id),"command":"","shell":False,"command_type":command.command_type,"payload":command.payload if isinstance(command.payload,dict) else {},"status":command.status,"priority":command.priority,"timeout_seconds":command.timeout_seconds}); dispatcher.mark_sent(command.id)
    except Exception as exc: db.rollback(); print(f"[runtime] persistent command poll skipped: {exc}")
    for command in [c for c in _commands.get(agent_id,[]) if c.get("status")=="pending"]: command["status"]="dispatched"; commands.append(command)
    _persist_agents(); return {"commands":commands}
@router.get("/agents/{agent_id}/commands/{command_id}")
def command_details(agent_id: str, command_id: str, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    try:
        parsed_agent_id = uuid.UUID(agent_id)
        parsed_command_id = uuid.UUID(command_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Command not found")
    DeviceAccessService(db).require_agent_access(user, parsed_agent_id)
    row = db.query(AgentCommand).filter(
        AgentCommand.id == parsed_command_id,
        AgentCommand.agent_id == parsed_agent_id,
        AgentCommand.command_type == "remote_script",
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Command not found")
    return {
        "id": str(row.id), "command_id": str(row.id), "agent_id": str(row.agent_id),
        "command_type": row.command_type, "status": row.status,
        "queued_at": row.queued_at.isoformat() if row.queued_at else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        "stdout": row.stdout, "stderr": row.stderr, "exit_code": row.exit_code,
        "result": row.result,
    }
@router.post("/agents/{agent_id}/commands/{command_id}/ack")
def acknowledge_command(agent_id:str,command_id:str,body:CommandAck,agent_token:str|None=None):
    _require_agent_token(agent_id,agent_token)
    for command in _commands.get(agent_id,[]):
        if command.get("id")==command_id:
            command["status"]=body.status; command["acknowledged_at"]=datetime.now(timezone.utc).isoformat(); _persist_agents(); return {"acknowledged":True,"command":command}
    raise HTTPException(status_code=404,detail="Command not found")
@router.post("/agents/{agent_id}/commands/{command_id}/result")
def command_result(agent_id:str,command_id:str,body:CommandResult,agent_token:str|None=None,db:Session=Depends(get_db)):
    agent=_require_agent_token(agent_id,agent_token)
    for command in _commands.get(agent_id,[]):
        if command.get("id")==command_id or command.get("command_id")==command_id:
            command["exit_code"]=body.exit_code; command["stdout"]=body.stdout; command["stderr"]=body.stderr
            if body.exit_code==0: command["status"]="completed"; agent["commands_completed"]=int(agent.get("commands_completed") or 0)+1
            else: command["status"]="pending"; command["retry_count"]=int(command.get("retry_count") or 0)+1; agent["commands_failed"]=int(agent.get("commands_failed") or 0)+1
            _persist_agents(); return {"ok":True,"command":command}
    try:
        dispatcher=AgentDispatcher(db); command=dispatcher.mark_completed(uuid.UUID(command_id),{"exit_code":body.exit_code,"stdout":body.stdout,"stderr":body.stderr}); key="commands_completed" if body.exit_code==0 else "commands_failed"; agent[key]=int(agent.get(key) or 0)+1; _persist_agents(); return {"ok":True,"command_id":str(command.id),"status":command.status}
    except Exception: db.rollback(); raise HTTPException(status_code=404,detail="Command not found")
@router.websocket("/agents/{agent_id}/stream")
async def agent_stream(websocket:WebSocket,agent_id:str,agent_token:str|None=None):
    agent=_agents.get(agent_id); stored_token=agent.get("agent_token") if agent else None
    if not agent or not agent_token or not stored_token or not secrets.compare_digest(agent_token,stored_token): await websocket.close(code=4401); return
    await websocket.accept()
    try:
        await websocket.send_json({"event":"connected","agent_id":agent_id})
        while True:
            message=await websocket.receive_text()
            if message.lower() in {"ping","heartbeat"}: await websocket.send_json({"event":"pong","agent_id":agent_id})
    except WebSocketDisconnect: return
@router.post("/remote/desktop")
def remote_desktop(body:RemoteDesktopBody,_user:User=Depends(require_mfa_for_actions)):
    agent=_agents.get(body.agent_id)
    if not agent: raise HTTPException(status_code=404,detail="Agent not found")
    session=remote_session_manager.create_session(agent_id=body.agent_id,session_type="desktop",metadata=body.model_dump()); return {"session_id":session.session_id,"session_type":"desktop","stream_path":f"/api/v1/remote-access/sessions/{session.session_id}/dashboard","status":session.status}
@router.post("/remote/terminal")
def remote_terminal(body:RemoteTerminalBody,_user:User=Depends(require_mfa_for_actions)):
    agent=_agents.get(body.agent_id)
    if not agent: raise HTTPException(status_code=404,detail="Agent not found")
    session=remote_session_manager.create_session(agent_id=body.agent_id,session_type="terminal",metadata=body.model_dump()); return {"session_id":session.session_id,"session_type":"terminal","stream_path":f"/api/v1/remote-access/sessions/{session.session_id}/dashboard","status":session.status}
