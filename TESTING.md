# Bhudi Online — Phase A+B Test Package

## What was fixed / added

### Phase A (backend boot)
- Fixed broken `backend/app/api/v1/router.py` (use-before-define + duplicates)
- Hardened `backend/app/main.py` (workers fail soft; WebSocket kept)
- Fixed `devices` endpoint → returns `{ "devices": [...] }`
- Added `device_repository.py`
- Import-safe stubs for empty endpoint modules
- **New** practical agent API under `/api/v1/runtime/*` (in-memory, always works)

### Phase B (unified agent)
- `agent/bhudi_agent.py` — single agent: enroll → heartbeat → poll → execute → result
- `agent/main.py` entrypoint
- `agent/agent_config.json` + env overrides

### Remote terminal & clipboard (native agent)
- Terminal: stdout/stderr streamed; dial/start/pipe failures sent as `type: error` on the session WebSocket
- Clipboard: `clipboard_set` / `clipboard_get` / `paste` with mandatory `clipboard_ack` or `clipboard_data` (no silent failure)
- Desktop input channel accepts clipboard messages top-level or nested under `input.payload`

## Quick local test (runtime path — no Postgres required for /runtime)

```bash
cd backend
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install fastapi uvicorn python-dotenv pydantic sqlalchemy requests
# Minimal: runtime endpoints don't need a live DB connection if those routes aren't hit.
# main.py imports SessionLocal which needs DATABASE_URL format valid at engine create.
export DATABASE_URL="${DATABASE_URL:-postgresql+psycopg://postgres:postgres@127.0.0.1:5432/bhudi}"
export JWT_SECRET_KEY=dev-secret
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

If Postgres is not running, SQLAlchemy may still create the engine; hitting auth/DB routes will fail.
**Runtime + devices/status work in-process without successful DB queries.**

In another terminal:

```bash
./scripts/smoke_test.sh http://127.0.0.1:8000
```

Agent:

```bash
cd agent
pip install -r requirements.txt
export BHUDI_SERVER_URL=http://127.0.0.1:8000
python main.py
```

Queue a command (after agent enrolled — check agent_identity.json):

```bash
curl -X POST http://127.0.0.1:8000/api/v1/runtime/agents/$AGENT_ID/commands \
  -H 'Content-Type: application/json' \
  -d '{"command":"whoami"}'
```

## Railway

Set `DATABASE_URL`, `JWT_SECRET_KEY`, deploy `backend/`.
Point agent: `BHUDI_SERVER_URL=https://bhudi-online-production.up.railway.app`

## Known limits (next sprints)
- `/runtime` is in-memory (lost on restart) — wire to Agent/AgentCommand tables next
- Full `/api/v1/agents/*` still depends on complete AgentService + Postgres schema
- Frontend auth/CORS must be verified against Railway
- Double-prefix risk reduced for agents router; verify OpenAPI paths under /docs
- Unicode character paste via `SendInput` + service-mode terminal worker (Session 0) still pending

---

## Remote terminal acceptance tests

| ID | Title | Steps | Expected |
|----|-------|-------|----------|
| T-01 | Happy path command | Open terminal session; run `whoami` / `echo hello` | stdout in portal; stderr empty |
| T-02 | Stderr capture | Run command that writes to stderr | stderr stream shows content |
| T-03 | Session targeting | Two sessions; command only to A | Only A executes |
| T-04 | Input isolation | Type into session A | Appears only in A |
| T-05 | Streaming output | Long continuous output | All `type: output` chunks arrive |
| T-06 | Shell selection | Start with `shell: cmd` and `powershell` | Correct process |
| T-07 | Working directory | Set `working_directory` | Shell starts in that cwd |
| T-08 | Close / kill | Send `close` during long command | Process ends; `session_closed` |
| T-09 | Dial / start failure | Stop agent or force bad shell | Portal sees `type: error` (not silent hang) |
| T-10 | Stdin write failure | Force closed stdin (if possible) | `type: error` with stdin write message |

**Manual checklist**
- [ ] T-01 through T-08 on interactive Windows agent
- [ ] T-09: confirm portal surfaces error when agent is offline mid-session start
- [ ] Agent log contains matching `[remote-terminal] error:` lines

## Clipboard / paste acceptance tests

Requires desktop **control** session (`session_mode=control`) and interactive user desktop.

| ID | Title | Steps | Expected |
|----|-------|-------|----------|
| C-01 | clipboard_set | Send `clipboard_set` with text | `clipboard_ack` status=ok; local Ctrl+V pastes text |
| C-02 | clipboard_get | Put text on Windows clipboard; send `clipboard_get` | `clipboard_data` with same text |
| C-03 | paste | Send `paste` with multi-line text while Notepad focused | Text appears; `clipboard_ack` status=ok |
| C-04 | Empty clipboard get | Clear clipboard; `clipboard_get` | status=ok, empty data (not error) |
| C-05 | No interactive desktop | Run agent without logged-on user (if feasible) | `clipboard_ack` status=error with visible message |
| C-06 | Nested payload | `type: input` + payload.type=`paste` | Same ack behavior as top-level |
| C-07 | Non-Windows agent | clipboard_* on Linux/macOS build | `clipboard_ack` status=error explaining platform |
| C-08 | Round-trip | set from portal → get from portal | Exact match; both acks ok |

**Message shapes (agent expects)**

```json
{ "type": "clipboard_set", "request_id": "uuid", "data": "text" }
{ "type": "clipboard_get", "request_id": "uuid" }
{ "type": "paste", "request_id": "uuid", "data": "text", "method": "clipboard" }
```

**Mandatory replies**
- Success set/paste: `{ "type": "clipboard_ack", "status": "ok", ... }`
- Success get: `{ "type": "clipboard_data", "status": "ok", "data": "..." }`
- Any failure: `{ "type": "clipboard_ack", "status": "error", "message": "..." }` — never silent

**Manual checklist**
- [ ] C-01, C-02, C-03, C-08 on Windows with user logged on
- [ ] C-05 or C-07 produces visible error in portal UI
- [ ] No clipboard operation completes without an ack frame on the wire

## Native agent unit tests

```bash
cd agent/native
go test ./... -count=1
```

Existing: `TestTerminalInputText` covers input envelope variants.
