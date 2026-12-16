from __future__ import annotations

import secrets
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from fastapi import WebSocket


_INPUT_EVENT_TYPES = frozenset(
    {
        "mouse",
        "mousemove",
        "mousedown",
        "mouseup",
        "click",
        "wheel",
        "keydown",
        "keyup",
        "keypress",
        "keyboard",
    }
)

# High-volume media / ack events must not fill the session transcript.
_NON_TRANSCRIPT_TYPES = frozenset(
    {
        "frame",
        "desktop_frame",
        "input_ack",
        "input_channel_ready",
        "session_attached",
        "agent_connected",
        "agent_disconnected",
        "clipboard_ack",
        "clipboard_data",
    }
)


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


@dataclass
class RemoteSessionState:
    session_id: str
    agent_id: str
    session_type: str
    command_id: str | None = None
    status: str = "pending"
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    input_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    dashboard_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    dashboard_connections: list[WebSocket] = field(default_factory=list)
    agent_connection: WebSocket | None = None
    dashboard_input_connections: list[WebSocket] = field(default_factory=list)
    agent_input_connection: WebSocket | None = None
    clipboard_enabled: bool = False
    clipboard_seen_requests: set[str] = field(default_factory=set)
    clipboard_request_order: deque[str] = field(default_factory=lambda: deque(maxlen=128))
    transcript: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=50))
    pending_dashboard_messages: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=100))
    pending_input_messages: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=100))

    def snapshot(self, *, include_input_token: bool = False) -> dict[str, Any]:
        snapshot = {
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "session_type": self.session_type,
            "command_id": self.command_id,
            "status": self.status,
            "metadata": self.metadata,
            "created_at": self.created_at,
            "agent_connected": self.agent_connection is not None,
            "dashboard_count": len(self.dashboard_connections),
            "input_channel_connected": self.agent_input_connection is not None,
            "transcript_length": len(self.transcript),
        }
        if include_input_token:
            snapshot["input_token"] = self.input_token
        return snapshot

    def valid_input_token(self, token: str | None) -> bool:
        return bool(token) and secrets.compare_digest(str(token), self.input_token)

    def valid_dashboard_token(self, token: str | None) -> bool:
        return bool(token) and secrets.compare_digest(str(token), self.dashboard_token)


class RemoteSessionManager:
    def __init__(self) -> None:
        self._sessions: dict[str, RemoteSessionState] = {}

    def new_session_id(self) -> str:
        return str(uuid4())

    def create_session(
        self,
        *,
        agent_id: UUID | str,
        session_type: str,
        metadata: dict[str, Any] | None = None,
        command_id: UUID | str | None = None,
        session_id: UUID | str | None = None,
    ) -> RemoteSessionState:
        resolved_session_id = str(session_id or self.new_session_id())
        state = RemoteSessionState(
            session_id=resolved_session_id,
            agent_id=str(agent_id),
            session_type=session_type,
            command_id=str(command_id) if command_id is not None else None,
            metadata=metadata or {},
        )
        self._sessions[resolved_session_id] = state
        return state

    def get_session(self, session_id: UUID | str) -> RemoteSessionState | None:
        return self._sessions.get(str(session_id))

    def get_input_token(self, session_id: UUID | str) -> str | None:
        state = self.get_session(session_id)
        return state.input_token if state is not None else None

    def attach_command(self, session_id: UUID | str, command_id: UUID | str) -> RemoteSessionState | None:
        state = self.get_session(session_id)
        if state is None:
            return None
        state.command_id = str(command_id)
        return state

    async def connect_dashboard(self, session_id: UUID | str, websocket: WebSocket) -> RemoteSessionState | None:
        state = self.get_session(session_id)
        await websocket.accept()
        if state is None:
            print(f"[remote-session] dashboard connect: unknown session_id={session_id}")
            try:
                await websocket.send_json({
                    "type": "error",
                    "message": "Session not found (expired, or different API instance). Start remote again.",
                })
            except Exception:
                pass
            await websocket.close(code=1008)
            return None

        if websocket.query_params.get("channel") == "input":
            token = websocket.query_params.get("token")
            if not state.valid_dashboard_token(token):
                await websocket.send_json({"type": "error", "message": "Invalid dashboard credentials."})
                await websocket.close(code=1008)
                return None
            state.dashboard_input_connections.append(websocket)
            await websocket.send_json({
                "type": "input_channel_ready",
                "session_id": state.session_id,
                "authenticated_at_ms": _now_ms(),
            })
            return state

        state.dashboard_connections.append(websocket)
        await websocket.send_json({
            "type": "session_state",
            "session": state.snapshot(),
            "buffer": list(state.transcript),
        })
        return state

    async def connect_agent(self, session_id: UUID | str, agent_id: UUID | str, websocket: WebSocket) -> RemoteSessionState | None:
        state = self.get_session(session_id)
        await websocket.accept()
        if state is None or state.agent_id != str(agent_id):
            print(
                f"[remote-session] agent connect rejected session={session_id} "
                f"agent={agent_id} known={state.agent_id if state else None}"
            )
            try:
                await websocket.send_json({
                    "type": "error",
                    "message": "Session not found or agent mismatch. Re-enroll agent and retry.",
                })
            except Exception:
                pass
            await websocket.close(code=1008)
            return None

        if websocket.query_params.get("channel") == "input":
            token = websocket.query_params.get("token")
            if not state.valid_input_token(token):
                await websocket.send_json({"type": "error", "message": "Invalid remote input credentials."})
                await websocket.close(code=1008)
                return None
            if state.agent_input_connection is not None:
                try:
                    await state.agent_input_connection.close(code=1012)
                except Exception:
                    pass
            state.agent_input_connection = websocket
            await websocket.send_json({
                "type": "input_channel_ready",
                "session": state.snapshot(),
                "authenticated_at_ms": _now_ms(),
            })
            while state.pending_input_messages:
                await websocket.send_json(state.pending_input_messages.popleft())
            return state

        if state.agent_connection is not None:
            try:
                await state.agent_connection.close(code=1012)
            except Exception:
                pass
        state.agent_connection = websocket
        state.status = "active"
        await websocket.send_json({"type": "session_attached", "session": state.snapshot()})
        await self._broadcast_to_dashboards(state, {"type": "agent_connected", "session": state.snapshot()})

        while state.pending_dashboard_messages:
            await websocket.send_json(state.pending_dashboard_messages.popleft())

        return state

    async def disconnect_dashboard(self, session_id: UUID | str, websocket: WebSocket) -> None:
        state = self.get_session(session_id)
        if state is None:
            return
        was_input = websocket in state.dashboard_input_connections
        if was_input:
            state.dashboard_input_connections.remove(websocket)
        if websocket in state.dashboard_connections:
            state.dashboard_connections.remove(websocket)
        if not state.dashboard_connections:
            state.clipboard_enabled = False
            state.clipboard_seen_requests.clear()
            state.clipboard_request_order.clear()
        if not was_input and not state.dashboard_connections and state.agent_connection is None:
            state.status = "idle"

    async def disconnect_agent(self, session_id: UUID | str, websocket: WebSocket | None = None) -> None:
        state = self.get_session(session_id)
        if state is None:
            return
        was_input = websocket is not None and state.agent_input_connection is websocket
        if websocket is None or state.agent_input_connection is websocket:
            state.agent_input_connection = None
        was_video = websocket is None or state.agent_connection is websocket
        if was_video:
            state.agent_connection = None
        if was_video:
            state.clipboard_enabled = False
            state.clipboard_seen_requests.clear()
            state.clipboard_request_order.clear()
        if was_input and not was_video:
            return
        if state.status != "closed":
            state.status = "waiting_for_agent"
        await self._broadcast_to_dashboards(state, {"type": "agent_disconnected", "session": state.snapshot()})

    async def relay_dashboard_message(self, session_id: UUID | str, message: dict[str, Any]) -> None:
        state = self.get_session(session_id)
        if state is None:
            return

        message_type = str(message.get("type") or "")

        # Clipboard permission is explicit and scoped to this live desktop session.
        if message_type == "clipboard_enable":
            enabled = message.get("enabled") is True
            if state.session_type != "desktop" or state.status == "closed" or "clipboard_text_v1" not in state.metadata.get("agent_capabilities", []):
                enabled = False
            state.clipboard_enabled = enabled
            if not enabled:
                state.clipboard_seen_requests.clear()
                state.clipboard_request_order.clear()
            for websocket in list(state.dashboard_connections):
                try:
                    await websocket.send_json({
                        "type": "clipboard_permission",
                        "session_id": state.session_id,
                        "enabled": state.clipboard_enabled,
                    })
                except Exception:
                    pass
            return

        # Clipboard is opt-in at the server and only relayed over the authenticated
        # desktop session's primary socket. Never put clipboard payloads in the
        # transcript or a reconnect queue.
        if message_type in {"clipboard_set", "clipboard_get"}:
            request_id = str(message.get("request_id") or "")
            text_value = message.get("data", "")
            valid_text = isinstance(text_value, str)
            size = len(text_value.encode("utf-8")) if valid_text else 0
            error = None
            if state.session_type != "desktop" or state.status == "closed" or not state.clipboard_enabled or "clipboard_text_v1" not in state.metadata.get("agent_capabilities", []):
                error = "Clipboard sync is not enabled or the agent does not support this protocol."
            elif not request_id or len(request_id) > 128 or not str(message.get("origin_id") or "").strip():
                error = "Clipboard request identifier or origin is invalid."
            elif request_id in state.clipboard_seen_requests:
                error = "Duplicate clipboard request was ignored."
            elif message_type == "clipboard_set" and (not valid_text or size > 65536):
                error = "Clipboard text must be plain text no larger than 64 KiB."
            elif message_type == "clipboard_get" and text_value not in ("", None):
                error = "Clipboard read requests must not include data."
            if error:
                for websocket in list(state.dashboard_connections):
                    try:
                        await websocket.send_json({
                            "type": "clipboard_ack", "session_id": state.session_id,
                            "request_id": request_id, "op": message_type,
                            "status": "error", "message": error,
                        })
                    except Exception:
                        pass
                return
            if request_id not in state.clipboard_seen_requests:
                if len(state.clipboard_request_order) == state.clipboard_request_order.maxlen:
                    expired = state.clipboard_request_order.popleft()
                    state.clipboard_seen_requests.discard(expired)
                state.clipboard_request_order.append(request_id)
                state.clipboard_seen_requests.add(request_id)
            if state.agent_connection is None:
                for websocket in list(state.dashboard_connections):
                    try:
                        await websocket.send_json({
                            "type": "clipboard_ack", "session_id": state.session_id,
                            "request_id": request_id, "op": message_type,
                            "status": "error", "message": "Remote agent is disconnected; clipboard request was not sent.",
                        })
                    except Exception:
                        pass
                return
            try:
                await state.agent_connection.send_json({
                    "type": "dashboard_message",
                    "payload": {
                        "type": message_type,
                        "session_id": state.session_id,
                        "request_id": request_id,
                        "origin_id": str(message.get("origin_id") or "")[:128],
                        **({"data": text_value} if message_type == "clipboard_set" else {}),
                    },
                })
            except Exception:
                state.clipboard_enabled = False
                for websocket in list(state.dashboard_connections):
                    try:
                        await websocket.send_json({
                            "type": "clipboard_ack", "session_id": state.session_id,
                            "request_id": request_id, "op": message_type,
                            "status": "error", "message": "Remote agent connection failed; clipboard request was not delivered.",
                        })
                    except Exception:
                        pass
            return

        if message_type in _INPUT_EVENT_TYPES:
            event_id = str(message.get("event_id") or "")
            if state.session_type != "desktop" or state.status == "closed" or not event_id or len(event_id) > 128 or (message_type in {"keydown", "keyup", "keypress", "keyboard"} and "keyboard_physical_v1" not in state.metadata.get("agent_capabilities", [])):
                for websocket in list(state.dashboard_input_connections):
                    try:
                        await websocket.send_json({
                            "type": "input_error", "event_id": event_id,
                            "message": "Input event rejected: invalid session, closed session, or missing event identifier.",
                        })
                    except Exception:
                        pass
                return
            enriched = dict(message)
            enriched["backend_received_at_ms"] = _now_ms()
            envelope = {"type": "input", "payload": enriched}
            if state.agent_input_connection is None:
                # Never queue stale keydown events: replaying them after reconnect
                # can leave a modifier or key held indefinitely.
                for websocket in list(state.dashboard_input_connections):
                    try:
                        await websocket.send_json({
                            "type": "input_error",
                            "event_id": str(message.get("event_id") or ""),
                            "message": "Remote input channel is unavailable; event was not delivered.",
                        })
                    except Exception:
                        pass
                return
            try:
                await state.agent_input_connection.send_json(envelope)
            except Exception:
                state.agent_input_connection = None
                for websocket in list(state.dashboard_input_connections):
                    try:
                        await websocket.send_json({
                            "type": "input_error", "event_id": event_id,
                            "message": "Remote input channel failed while sending; event was not confirmed.",
                        })
                    except Exception:
                        pass
            return

        # Older portal builds sent terminal_input/data. Normalize that
        # legacy shape to the command envelope consumed by native agents.
        if state.session_type == "terminal" and message.get("type") == "terminal_input":
            message = {
                **message,
                "type": "command",
                "command": str(message.get("data") or "").rstrip("\r\n"),
            }
        envelope = {"type": "dashboard_message", "payload": message}
        if message.get("type") == "close":
            state.status = "closed"

        if state.agent_connection is None:
            state.pending_dashboard_messages.append(envelope)
            return

        await state.agent_connection.send_json(envelope)

    async def relay_agent_message(self, session_id: UUID | str, message: dict[str, Any]) -> None:
        state = self.get_session(session_id)
        if state is None:
            return

        event_type = str(message.get("type") or "")
        if event_type == "clipboard_data":
            clipboard_value = message.get("data")
            if state.session_type != "desktop" or not state.clipboard_enabled or not isinstance(clipboard_value, str) or len(clipboard_value.encode("utf-8")) > 65536:
                message = {
                    "type": "clipboard_ack",
                    "session_id": state.session_id,
                    "request_id": str(message.get("request_id") or ""),
                    "op": "clipboard_get",
                    "status": "error",
                    "message": "Remote clipboard response was invalid or exceeded 64 KiB.",
                }
                event_type = "clipboard_ack"
        # Never buffer full JPEG frames (or high-rate acks) in the transcript —
        # that was a major source of lag and memory growth during remote desktop.
        if event_type not in _NON_TRANSCRIPT_TYPES and not event_type.startswith("input_"):
            state.transcript.append(message)

        if event_type in {"ready", "desktop_ready"}:
            state.status = "active"
        if event_type == "desktop_ready":
            capabilities = message.get("capabilities")
            if isinstance(capabilities, list):
                state.metadata["agent_capabilities"] = [value for value in capabilities if isinstance(value, str)][:32]
        elif event_type == "session_closed":
            state.status = "closed"
        if event_type in {"input_ack", "input_error"}:
            dead: list[WebSocket] = []
            for websocket in state.dashboard_input_connections:
                try:
                    await websocket.send_json(message)
                except Exception:
                    dead.append(websocket)
            for websocket in dead:
                if websocket in state.dashboard_input_connections:
                    state.dashboard_input_connections.remove(websocket)
            return

        if event_type.startswith("input_") or event_type == "input_channel_ready":
            return
        await self._broadcast_to_dashboards(state, message)

    async def close_session(self, session_id: UUID | str, reason: str = "closed_by_operator") -> RemoteSessionState | None:
        state = self.get_session(session_id)
        if state is None:
            return None
        state.status = "closed"
        state.clipboard_enabled = False
        message = {"type": "close", "reason": reason, "session_id": state.session_id}
        if state.agent_connection is not None:
            await state.agent_connection.send_json(message)
        if state.agent_input_connection is not None:
            try:
                await state.agent_input_connection.send_json(message)
            except Exception:
                pass
        await self._broadcast_to_dashboards(state, {"type": "session_closed", "reason": reason, "session": state.snapshot()})
        for websocket in state.dashboard_input_connections:
            try:
                await websocket.send_json({"type": "session_closed", "reason": reason, "session": state.snapshot()})
            except Exception:
                pass
        return state

    async def _broadcast_to_dashboards(self, state: RemoteSessionState, message: dict[str, Any]) -> None:
        dead: list[WebSocket] = []
        for websocket in state.dashboard_connections:
            try:
                await websocket.send_json(message)
            except Exception:
                dead.append(websocket)
        for websocket in dead:
            if websocket in state.dashboard_connections:
                state.dashboard_connections.remove(websocket)


remote_session_manager = RemoteSessionManager()
