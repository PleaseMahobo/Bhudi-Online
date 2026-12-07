# Bhudi RMM Phase 2 — Control Plane Integrity and Tactical Agent Parity

**Status:** Engineering audit and implementation specification  
**Base:** `main` at `721f9370463e7f561b8881683efa453c83bf2c69`  
**Scope:** Bhudi-Online repository only  
**Production changes:** None. No production migration or deployment is authorized by this document.

## 1. Target architecture

Bhudi's canonical managed-resource hierarchy is:

```text
Tenant
  └── Organization
        └── Site (optional assignment)
              └── Device (authoritative managed endpoint)
                    └── Agent (runtime identity / connected service)
                          └── Capabilities and operations
```

The Tenant remains the security isolation root. Organization and Site classify the managed estate within that tenant. Device is the durable endpoint record and owns inventory, health, monitoring, policies, automation targets, alerts, and remote-operation context. Agent is the installed runtime identity: enrollment credentials, machine identity, version, heartbeat, connectivity, command transport, and execution results.

Agent ownership must be derived from its Device relationship. Do not treat duplicate Agent organization/site fields as an independent source of truth.

## 2. Audit findings from merged Phase 1

### 2.1 Assignment integrity is incomplete

The current `backend/app/api/v1/endpoints/device_assignment.py`:

- Resolves an Agent by primary key or `agent_uuid`, rather than resolving the canonical Device first.
- Performs unscoped Agent and Device lookups.
- Does not require an authenticated user or an explicit tenant authorization dependency.
- Can update Organization while leaving a previous Site untouched.
- Can resolve a Site's Organization without consistently applying that Organization to both Device and Agent.
- Mirrors state into the in-memory runtime Agent dictionary, retaining a second projection of ownership data.

**Required behavior:** address assignment by Device ID, resolve the acting user's authorized tenant, lock and load the Device within that tenant, validate the requested Organization and Site against the same tenant, and commit a single atomic assignment. An Organization change with no Site supplied must either clear the old Site or be rejected; it must never preserve a Site from the previous Organization.

### 2.2 Relational constraints do not prove hierarchy consistency

Phase 1 added independent foreign keys from Agent and Device to Organization and Site. Independent foreign keys prove that referenced rows exist; they do not prove that the Site belongs to the selected Organization or Tenant.

**Required behavior:** add database-enforced composite ownership constraints (or equivalent normalized relationships) so invalid cross-tenant and cross-organization assignments cannot be persisted by an API bug, worker, script, or direct SQL. Design the migration against the actual deployed schema and existing data. Do not assume a clean database.

### 2.3 Agent and Device ownership fields are duplicated

Both models currently carry `organization_id` and `site_id`, while Agent also has a one-to-one `device_id` relationship.

**Required behavior:** Device owns Organization/Site assignment. Agent ownership is resolved through Device. During compatibility transition, any legacy Agent fields must be read-only projections, kept synchronized by one service, and removed only after all consumers have migrated. No independent writes to Agent ownership fields.

### 2.4 Remote operations need tenant-bound authorization

The inspected `backend/app/api/v1/endpoints/remote_access.py` handlers authenticate users and apply MFA to privileged actions, but accept an `agent_id` and pass it into command dispatch without an explicit tenant-ownership check at the operation boundary. The dispatcher resolves Agent by ID; it does not receive the acting user's tenant scope.

**Required behavior:** every operation resolves Device within the caller's authorized tenant and then resolves its active Agent. Apply this to desktop, terminal, file browser, registry, task manager, PowerShell/CMD, event viewer, reboot, patching, scripts, file transfer, automation, command history, result retrieval, and WebSocket session attachment. Use the same authorization service for HTTP and WebSocket paths. Return non-disclosing 404 responses for resources outside the caller's scope.

### 2.5 Agent command credentials and transport need hardening

The inspected legacy agent command endpoint compares a supplied token with `Agent.enrollment_token`. The native Bhudi agent currently sends its runtime token in query parameters on polling/result URLs. Query-string credentials can be captured by reverse-proxy, access, and tracing logs.

**Required behavior:** keep enrollment credentials separate from runtime credentials; store only a one-way hash of runtime credentials; transmit runtime credentials in an Authorization header; use constant-time verification; support rotation/revocation; never log tokens. Preserve a versioned compatibility path only for already deployed agents and retire it after rollout.

## 3. Tactical RMM patterns to adopt

Tactical's public agent implementation and documentation demonstrate these useful patterns:

1. A long-running system service independent of the technician UI.
2. A server-owned queue: policy, scripts, patching, and tasks are queued centrally.
3. Agent-side reconnect/recovery: missed work is discovered after reconnect rather than requiring the endpoint to remain online at the scheduled instant.
4. A message-driven RPC handler with explicit operation dispatch and asynchronous task execution.
5. A separate scheduled check runner with per-check timeout and result reporting.
6. Structured check-in data and separate system inventory/monitoring collection.
7. Explicit execution result reporting, task timeouts, and agent-side operational logging.
8. Platform-specific implementations behind a common agent protocol.
9. Separate interactive remote desktop transport from general command/control traffic.

Bhudi should retain its existing native Go service, support/tray process, native remote desktop implementation, and existing backend capabilities. Do not import Tactical source files or create a parallel agent. Implement feature parity through Bhudi's own protocol and control plane.

## 4. Bhudi agent capability assessment

| Capability | Current Bhudi evidence | Engineering direction |
|---|---|---|
| Windows service agent | Native Go service under LocalSystem | Keep; add robust service lifecycle, watchdog health, graceful stop |
| Enrollment | Tenant enrollment secret; persistent local identity | Separate one-time enrollment from rotatable runtime credential |
| Heartbeat | HTTP heartbeat with CPU, memory, disk and IP | Device-scoped telemetry ingestion; bounded retries and jitter |
| Command delivery | HTTP polling, sequential command execution | Durable queue, claim/lease/ack/result lifecycle, bounded concurrency |
| Script execution | Native shell execution and backend script service | Signed/validated payloads, execution policy, timeout, output cap, audit |
| Monitoring checks | Metrics and backend monitoring services | Tactical-style check definitions, schedules, thresholds, results |
| Hardware/software inventory | Existing inventory modules; native production path is less complete | Native collector for hardware, OS, disks, network, software, services |
| Patch management | Windows Update scan/install commands exist | Add approval policy, rings, maintenance windows, reboot policy, reporting |
| Remote desktop | Native capture/input and WebSocket session path | Keep separate transport; session authorization, reconnect, bounded backpressure |
| Remote terminal | Native WebSocket terminal | Session authorization, PTY/console support, lifecycle and audit |
| File transfer/browser | Backend capability routes and agent modules exist in project | Device-scoped authorization, chunking, integrity, resume, safe path policy |
| Services / processes / event logs / registry | Capability endpoints and agent modules are present in part | Complete platform-aware operations with explicit permissions and audit |
| Software deployment | Existing Python/backend modules | Bring execution into the native agent protocol; add package policy and results |
| Self-update | Build/install paths exist | Signed manifests, staged rollout, health check, rollback |
| Linux/macOS | Native build-tagged modules and platform support paths | Bring feature coverage to parity; avoid claiming support until CI/E2E proves it |

## 5. Implementation sequence

### Phase 2A — Canonical hierarchy integrity (first)

- Add a single Device ownership/assignment service.
- Enforce tenant → Organization → Site → Device consistency in application validation and PostgreSQL constraints.
- Make Organization reassignment clear or validate Site atomically.
- Resolve Device first; resolve its Agent only for runtime actions.
- Stop writing ownership fields independently to Agent.
- Add PostgreSQL tests with at least two tenants, one Organization per tenant (matching the current 1:1 model), and multiple Sites. Include cross-tenant and cross-organization negative cases, reassignment, unassigned Site, and concurrent assignment.

**Acceptance:** invalid hierarchy writes fail at both service and database layers; valid assignment is atomic; Agent cannot disagree with Device.

### Phase 2B — Tenant authorization on every control-plane path

- Add a shared `require_device_access(user, device_id)` / scoped repository pattern backed by the existing authorization service.
- Apply to all Device-facing REST endpoints, workers, command dispatch, command results, session creation, and WebSocket attachment.
- Ensure MSP multi-client access is derived from explicit grants, not a user-supplied tenant or organization ID.
- Ensure every queued command is associated with a Device and its currently enrolled Agent.
- Audit actor, tenant, organization, site, device, agent, operation, command ID, and outcome.

**Acceptance:** tenant A cannot read, mutate, queue work for, attach to, or retrieve results for tenant B's Device/Agent/session. Quarantined, disabled, revoked, or untrusted Agents cannot execute commands.

### Phase 2C — Agent protocol and execution engine

- Replace query-string runtime credentials with Authorization headers and hashed credential storage.
- Add a versioned protocol envelope: message ID, agent ID, device ID, command ID, issued-at, expiry, operation, payload, idempotency key, and integrity metadata.
- Add command lease/claim, acknowledgement, heartbeat, result, retry, expiry, cancellation, and deduplication semantics.
- Use bounded concurrency and per-command contexts/timeouts; never let one slow remote operation stall heartbeat or other commands.
- Add reconnect with exponential backoff and jitter, bounded HTTP/WebSocket timeouts, and graceful shutdown.
- Keep desktop/terminal streams separate from command/control and enforce short-lived session credentials.

**Acceptance:** command delivery is at-least-once with idempotent execution/result handling; offline endpoints recover eligible queued work; heartbeats continue during long-running patch/remote tasks.

### Phase 2D — Tactical capability parity

Implement in the canonical control plane, in this order:

1. Inventory refresh (hardware, OS, software, disks, network, services).
2. Monitoring checks (CPU, memory, disk, service, event log, ping, custom script), schedules, thresholds, and alerts.
3. Script library, signed/versioned script definitions, execution policies, schedules, output capture, and audit.
4. Windows patch scan/install policies, approval rings, maintenance windows, reboot handling, and compliance reports.
5. File browser and resumable transfer with integrity verification.
6. Process/service/event log/registry operations.
7. Software deployment and agent self-update with signed artifacts and staged rollout.
8. Linux/macOS parity after Windows CI and E2E gates pass.

Every capability targets a Device. The control plane resolves the current eligible Agent and sends work through the same queue. A disconnected or replaced Agent must not orphan the Device's inventory, history, policy, alerts, or automation.

### Phase 2E — Production rollout gates

- Disposable PostgreSQL migration tests and full Alembic graph validation.
- Backend unit/integration tests and tenant-isolation matrix.
- Windows native-agent build and installer validation.
- Real endpoint E2E: install, enrollment, heartbeat, inventory, command, result, reconnect, patch scan, remote desktop input, terminal, file transfer, upgrade, uninstall.
- Deploy to a non-production environment first.
- Inspect production schema and deployment state before any production migration. No production migration until separately authorized.

## 6. Required security and reliability invariants

- Tenant is the isolation root; client-supplied tenant IDs never establish authorization.
- A Site must belong to the same Organization and Tenant as its Device.
- Device is the only authoritative managed endpoint identity.
- Agent is a replaceable runtime identity attached to one Device.
- Commands are issued to a Device and executed only by its current, authorized Agent.
- Agent credentials are never stored or transmitted in URLs or logs.
- Every privileged operation is auditable and bound to an authorized user, tenant, Device, Agent, and session.
- Quarantine, disablement, revocation, and tenant reassignment invalidate outstanding execution authority.
- Long-running work cannot starve heartbeat, command acknowledgement, or result delivery.
- Remote desktop/terminal sessions expire, are independently authorized, and cannot be attached by guessing IDs.
- No parallel RMM hierarchy or independent feature-specific device registry is introduced.

## 7. Upstream references

- Tactical RMM agent source: https://github.com/amidaware/rmmagent
- Tactical RMM server: https://github.com/amidaware/tacticalrmm
- Tactical RMM documentation: https://docs.tacticalrmm.com/
- How Tactical RMM works: https://docs.tacticalrmm.com/howitallworks/

This specification uses upstream architecture and feature behavior as a reference. Bhudi implementation must be independently designed and must respect upstream licensing; do not copy upstream implementation code into Bhudi without a separate license review.
