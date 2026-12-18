'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { useSearchParams } from 'next/navigation';
import { Loader2, Monitor, RefreshCw, Terminal, Wifi, XCircle } from 'lucide-react';
import { getDevices } from '@/lib/api';
import MfaRequiredPanel from '@/shared/components/MfaRequiredPanel';
import { useMfaGate } from '@/shared/hooks/useMfaGate';

type Device = { id: string; device_id?: string; agent_id?: string; hostname?: string; name?: string; status?: string; agent_version?: string };
type MonitorInfo = { index: number; name: string; width: number; height: number; primary?: boolean };
const API_BASE = '';
const MIN_REMOTE_DESKTOP_AGENT_VERSION = '2.2.15';
const MAX_PENDING_INPUTS = 256;

function parseVersion(value?: string): number[] | null {
  if (!value) return null;
  const match = value.trim().replace(/^v/i, '').match(/^(\d+)\.(\d+)\.(\d+)/);
  return match ? match.slice(1).map(Number) : null;
}
function isVersionAtLeast(actual?: string, minimum = MIN_REMOTE_DESKTOP_AGENT_VERSION): boolean | null {
  const a = parseVersion(actual); const b = parseVersion(minimum); if (!a || !b) return null;
  for (let i = 0; i < Math.max(a.length, b.length); i += 1) { const av = a[i] ?? 0; const bv = b[i] ?? 0; if (av > bv) return true; if (av < bv) return false; }
  return true;
}
function apiHttpBase(): string { const raw = (process.env.NEXT_PUBLIC_API_URL || 'https://bhudi-online-production.up.railway.app').trim(); return raw.replace(/\/$/, ''); }
function wsBase(): string { return apiHttpBase().replace(/^http/, 'ws'); }
function authHeaders(): HeadersInit { return { 'Content-Type': 'application/json', Accept: 'application/json' }; }
function mouseButtonName(button: number): 'left' | 'middle' | 'right' { if (button === 2) return 'right'; if (button === 1) return 'middle'; return 'left'; }

export default function RemoteAccessConsole() {
  const { blocked: mfaBlocked } = useMfaGate(); const searchParams = useSearchParams();
  const [devices, setDevices] = useState<Device[]>([]); const [agentId, setAgentId] = useState('');
  const [mode, setMode] = useState<'desktop' | 'terminal'>('desktop'); const [shell, setShell] = useState('powershell');
  const [busy, setBusy] = useState(false); const [error, setError] = useState(''); const [sessionId, setSessionId] = useState<string | null>(null);
  const [status, setStatus] = useState('Idle'); const [termLog, setTermLog] = useState(''); const [termInput, setTermInput] = useState('');
  const [hasFrame, setHasFrame] = useState(false); const [monitors, setMonitors] = useState<MonitorInfo[]>([]); const [monitorIndex, setMonitorIndex] = useState(-1);
  const [fitMode, setFitMode] = useState<'contain' | 'width'>('contain'); const [inputLatencyMs, setInputLatencyMs] = useState<number | null>(null);
  const selectedDevice = devices.find((d) => deviceAgentId(d) === agentId);
  const selectedAgentVersion = selectedDevice?.agent_version; const remoteDesktopCompatible = isVersionAtLeast(selectedAgentVersion);
  const wsRef = useRef<WebSocket | null>(null); const inputWsRef = useRef<WebSocket | null>(null); const canvasRef = useRef<HTMLCanvasElement | null>(null); const frameSize = useRef({ w: 1280, h: 720 });
  const inputSeqRef = useRef(0); const pendingInputsRef = useRef(new Map<string, { browserSentAtMs: number; ackAtMs: number; windowsInputAtMs?: number }>());
  const frameBusyRef = useRef(false); const latestFrameRef = useRef(0); const lastMouseSentRef = useRef(0);
  const pressedKeysRef = useRef(new Map<string, { key: string; code: string }>());
  const [clipboardEnabled, setClipboardEnabled] = useState(false);
  const [desktopCapabilities, setDesktopCapabilities] = useState<string[]>([]);
  const [clipboardStatus, setClipboardStatus] = useState('Clipboard sync is off');
  const [remoteClipboardText, setRemoteClipboardText] = useState<string | null>(null);
  const clipboardRequestsRef = useRef(new Map<string, string>());
  const clipboardOriginRef = useRef('');
  const loadDevices = useCallback(async () => { try { const rows = await getDevices().catch(() => []); setDevices(Array.isArray(rows) ? (rows as Device[]) : []); } catch { setDevices([]); } }, []);
  useEffect(() => { void loadDevices(); const id = setInterval(loadDevices, 15000); return () => clearInterval(id); }, [loadDevices]);
  useEffect(() => { const a = searchParams.get('agent') || searchParams.get('device') || ''; const m = searchParams.get('mode'); if (a) setAgentId(a); if (m === 'desktop' || m === 'terminal') setMode(m); }, [searchParams]);
  useEffect(() => () => { releasePressedKeys(); inputWsRef.current?.close(); wsRef.current?.close(); }, []);
  useEffect(() => { const blur = () => releasePressedKeys(); const visibility = () => { if (document.visibilityState !== 'visible') releasePressedKeys(); }; window.addEventListener('blur', blur); document.addEventListener('visibilitychange', visibility); return () => { window.removeEventListener('blur', blur); document.removeEventListener('visibilitychange', visibility); }; });
  function deviceAgentId(d: Device): string { return String(d.agent_id || d.device_id || d.id || ''); }
  function sendInput(payload: Record<string, unknown>): boolean {
    const type = String(payload.type || '');
    const desktopEvent = ['mouse', 'mousemove', 'mousedown', 'mouseup', 'click', 'wheel', 'keydown', 'keyup', 'keypress', 'keyboard'].includes(type);
    const keyboardEvent = ['keydown', 'keyup', 'keypress', 'keyboard'].includes(type);
    if (keyboardEvent && !desktopCapabilities.includes('keyboard_physical_v1')) { setError('Keyboard input unavailable: waiting for a compatible agent protocol handshake. Upgrade to Bhudi Agent 2.2.15 or later.'); return false; }
    const ws = desktopEvent ? (inputWsRef.current?.readyState === WebSocket.OPEN ? inputWsRef.current : null) : (wsRef.current?.readyState === WebSocket.OPEN ? wsRef.current : null);
    if (!ws) { setError(desktopEvent ? 'Input not sent: authenticated control channel unavailable.' : 'Session connection unavailable.'); return false; }
    const safetyRelease = payload.synthetic_release === true;
    if (desktopEvent && pendingInputsRef.current.size >= MAX_PENDING_INPUTS && !safetyRelease) { setError('Input queue full; event was not sent.'); return false; }
    const eventId = `input-${Date.now()}-${inputSeqRef.current + 1}`;
    inputSeqRef.current += 1;
    const browserSentAtMs = Date.now();
    const message = { ...payload, event_id: eventId, browser_sent_at_ms: browserSentAtMs };
    if (desktopEvent && !safetyRelease) { pendingInputsRef.current.set(eventId, { browserSentAtMs, ackAtMs: 0 }); window.setTimeout(() => { if (pendingInputsRef.current.has(eventId)) { pendingInputsRef.current.delete(eventId); setError('No acknowledgement received for input event ' + eventId + '. Check the remote control channel.'); } }, 8000); }
    try { ws.send(JSON.stringify(message)); return true; }
    catch { pendingInputsRef.current.delete(eventId); setError('Input send failed; event was not delivered.'); return false; }
  }
  function releasePressedKeys() {
    const keys = Array.from(pressedKeysRef.current.entries());
    for (const [code, item] of keys) {
      if (sendInput({ type: 'keyup', key: item.key, code: item.code, synthetic_release: true })) pressedKeysRef.current.delete(code);
    }
  }
  function setClipboardPermission(enabled: boolean) {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) { setClipboardStatus('Clipboard permission was not changed: session is disconnected.'); return; }
    try {
      ws.send(JSON.stringify({ type: 'clipboard_enable', enabled }));
      setClipboardEnabled(enabled);
      setRemoteClipboardText(null);
      setClipboardStatus(enabled ? 'Enabling clipboard sync for this session…' : 'Disabling clipboard sync…');
      if (enabled) clipboardOriginRef.current = clipboardOriginRef.current || ('origin-' + Date.now());
    } catch { setClipboardStatus('Could not update clipboard permission.'); }
  }
  function sendClipboardMessage(type: 'clipboard_set' | 'clipboard_get', data?: string) {
    if (!clipboardEnabled) { setClipboardStatus('Enable clipboard sync for this session first.'); return; }
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) { setClipboardStatus('Not sent: remote session is disconnected.'); return; }
    const requestId = 'clip-' + Date.now() + '-' + Math.random().toString(36).slice(2, 10);
    clipboardRequestsRef.current.set(requestId, type);
    try { ws.send(JSON.stringify({ type, request_id: requestId, origin_id: clipboardOriginRef.current, ...(type === 'clipboard_set' ? { data: data ?? '' } : {}) })); setClipboardStatus(type === 'clipboard_set' ? 'Sending text to remote clipboard…' : 'Requesting remote clipboard…'); window.setTimeout(() => { if (clipboardRequestsRef.current.has(requestId)) { clipboardRequestsRef.current.delete(requestId); setClipboardStatus('No clipboard acknowledgement received. The remote operation may not have completed.'); } }, 10000); }
    catch { clipboardRequestsRef.current.delete(requestId); setClipboardStatus('Clipboard request failed to send.'); }
  }
  async function sendLocalClipboard() {
    if (!clipboardEnabled) { setClipboardStatus('Enable clipboard sync for this session first.'); return; }
    if (!navigator.clipboard?.readText) { setClipboardStatus('Browser clipboard read access is unavailable.'); return; }
    try { const value = await navigator.clipboard.readText(); if (new TextEncoder().encode(value).length > 65536) throw new Error('Clipboard text exceeds 64 KiB.'); sendClipboardMessage('clipboard_set', value); }
    catch (e) { setClipboardStatus(e instanceof Error ? e.message : 'Clipboard permission denied.'); }
  }
  async function copyRemoteClipboard() {
    if (remoteClipboardText === null) return;
    if (!navigator.clipboard?.writeText) { setClipboardStatus('Browser clipboard write access is unavailable.'); return; }
    try { await navigator.clipboard.writeText(remoteClipboardText); setClipboardStatus('Remote text copied to this device clipboard.'); }
    catch (e) { setClipboardStatus(e instanceof Error ? e.message : 'Browser denied clipboard write permission.'); }
  }
  function drawFrame(b64: string, w?: number, h?: number, inputEventId?: string, seq?: number) {
    const canvas = canvasRef.current; if (!canvas) return;
    const frameSeq = typeof seq === 'number' ? seq : ++latestFrameRef.current;
    if (typeof seq === 'number') latestFrameRef.current = Math.max(latestFrameRef.current, seq);
    if (frameBusyRef.current) return;
    frameBusyRef.current = true;
    let settled = false;
    const clearBusy = () => {
      if (settled) return;
      settled = true;
      frameBusyRef.current = false;
      window.clearTimeout(busyTimer);
    };
    const busyTimer = window.setTimeout(clearBusy, 500);
    const img = new Image();
    img.onload = () => {
      try {
        if (frameSeq < latestFrameRef.current) return;
        const displayedAtMs = Date.now();
        const width = w || img.width || frameSize.current.w; const height = h || img.height || frameSize.current.h;
        frameSize.current = { w: width, h: height }; canvas.width = width; canvas.height = height;
        const ctx = canvas.getContext('2d'); if (!ctx) return; ctx.drawImage(img, 0, 0, width, height); setHasFrame(true);
        if (inputEventId) {
          const timing = pendingInputsRef.current.get(inputEventId);
          if (timing?.browserSentAtMs) {
            setInputLatencyMs(Math.max(0, displayedAtMs - timing.browserSentAtMs));
            pendingInputsRef.current.delete(inputEventId);
          }
        }
      } finally {
        clearBusy();
      }
    };
    img.onerror = () => { clearBusy(); };
    img.src = b64.startsWith('data:') ? b64 : `data:image/jpeg;base64,${b64}`;
  }
  async function startSession() {
    if (mfaBlocked) { setError('Enable MFA at /mfa/setup before remote access.'); return; }
    if (!agentId) { setError('Select a device / agent first.'); return; }
    setBusy(true); setError(''); setStatus('Queueing session…'); setHasFrame(false); setMonitors([]); setTermLog(''); setInputLatencyMs(null); setDesktopCapabilities([]); inputSeqRef.current = 0; pendingInputsRef.current.clear(); frameBusyRef.current = false; latestFrameRef.current = 0; inputWsRef.current?.close(); wsRef.current?.close();
    try {
      const path = mode === 'desktop' ? '/api/v1/remote-access/desktop' : '/api/v1/remote-access/terminal';
      const body = mode === 'desktop' ? { agent_id: agentId, session_mode: 'control', display_protocol: 'native', monitor_index: monitorIndex } : { agent_id: agentId, shell };
      const res = await fetch(API_BASE + path, { method: 'POST', headers: authHeaders(), credentials: 'include', cache: 'no-store', body: JSON.stringify(body) });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) { const detail = data.detail; const msg = (typeof detail === 'object' && detail?.message) || (typeof detail === 'string' && detail) || res.statusText || 'Failed to start'; if (res.status === 403 && (detail?.code === 'mfa_setup_required' || String(msg).toLowerCase().includes('mfa'))) throw new Error('Enable MFA at /mfa/setup before remote access.'); throw new Error(String(msg)); }
      const sid = data.session_id as string; if (!sid) throw new Error('No session_id returned'); setSessionId(sid); setStatus('Connecting…');
      const inputToken = mode === 'desktop' ? data?.dashboard_token as string | undefined : undefined;
      if (mode === 'desktop' && !inputToken) throw new Error('Remote session did not return an authenticated session credential.');
      const streamUrl = mode === 'desktop'
        ? `${wsBase()}/api/v1/remote-access/sessions/${sid}/dashboard?channel=dashboard&token=${encodeURIComponent(inputToken!)}`
        : `${wsBase()}/api/v1/remote-access/sessions/${sid}/dashboard`;
      const ws = new WebSocket(streamUrl); wsRef.current = ws;
      ws.onopen = () => setStatus(mode === 'desktop' ? 'Video connected — waiting for agent' : 'Connected — waiting for agent'); ws.onerror = () => setError('Remote desktop stream failed to connect. Check the agent connection and session authorization.'); ws.onclose = () => { if (wsRef.current === ws) setStatus('Disconnected'); };
      ws.onmessage = (ev) => { try { const msg = JSON.parse(String(ev.data)); const type = msg.type as string; if (type === 'desktop_ready') { setStatus('Desktop ready'); setDesktopCapabilities(Array.isArray(msg.capabilities) ? msg.capabilities.filter((v: unknown): v is string => typeof v === 'string') : []); if (Array.isArray(msg.monitors)) setMonitors(msg.monitors); } else if (type === 'terminal_ready') { const version = String(msg.agent_version || 'unknown'); setStatus(`Terminal ready · agent v${version} · ${String(msg.shell || 'shell')}`); } else if (type === 'clipboard_permission') { setClipboardEnabled(msg.enabled === true); setClipboardStatus(msg.enabled === true ? 'Clipboard sync enabled for this session.' : 'Clipboard sync is off'); } else if (type === 'agent_disconnected' || type === 'session_closed') { setClipboardEnabled(false); setRemoteClipboardText(null); setClipboardStatus('Clipboard sync disabled because the remote session disconnected.'); setStatus('Agent disconnected'); releasePressedKeys(); } else if (type === 'clipboard_ack' && msg.request_id) { const op = clipboardRequestsRef.current.get(String(msg.request_id)); clipboardRequestsRef.current.delete(String(msg.request_id)); setClipboardStatus(msg.status === 'ok' ? (op === 'clipboard_set' ? 'Remote clipboard updated.' : 'Remote clipboard request completed.') : String(msg.message || 'Clipboard operation failed.')); } else if (type === 'clipboard_data' && msg.request_id) { const requestId = String(msg.request_id); const expected = clipboardRequestsRef.current.get(requestId) === 'clipboard_get'; clipboardRequestsRef.current.delete(requestId); if (expected && msg.status === 'ok' && typeof msg.data === 'string') { setRemoteClipboardText(msg.data); setClipboardStatus('Remote text received. Press Copy remote text to place it on this device clipboard.'); } else setClipboardStatus(expected ? String(msg.message || 'Could not read remote clipboard.') : 'Unmatched remote clipboard response ignored.'); } else if (type === 'frame' || type === 'desktop_frame') { const b64 = msg.data || msg.frame || msg.image; if (typeof b64 === 'string') drawFrame(b64, msg.width, msg.height, msg.input_event_id, typeof msg.seq === 'number' ? msg.seq : undefined); } else if (type === 'terminal_output' || type === 'stdout' || type === 'output') { const chunk = String(msg.data || msg.output || msg.text || ''); if (chunk) setTermLog((prev) => (prev + chunk).slice(-20000)); } else if (type === 'error') setError(String(msg.message || msg.error || 'Remote session error')); else if (type === 'status') setStatus(String(msg.message || msg.status || 'Active')); } catch {} };
      if (mode === 'desktop') {
        const inputUrl = `${wsBase()}/api/v1/remote-access/sessions/${sid}/dashboard?channel=input&token=${encodeURIComponent(inputToken!)}`;
        const inputWs = new WebSocket(inputUrl); inputWsRef.current = inputWs;
        inputWs.onopen = () => setStatus('Control connected — waiting for agent');
        inputWs.onerror = () => setError('Remote control input channel failed to authenticate.');
        inputWs.onclose = () => { if (inputWsRef.current === inputWs) inputWsRef.current = null; };
        inputWs.onmessage = (ev) => { try { const msg = JSON.parse(String(ev.data)); if (msg.type === 'input_ack' && msg.event_id) { const timing = pendingInputsRef.current.get(String(msg.event_id)); if (timing) { timing.ackAtMs = Date.now(); timing.windowsInputAtMs = Number(msg.windows_input_at_ms || 0) || undefined; setInputLatencyMs(Math.max(0, timing.ackAtMs - timing.browserSentAtMs)); pendingInputsRef.current.delete(String(msg.event_id)); } } else if (msg.type === 'input_error') { if (msg.event_id) pendingInputsRef.current.delete(String(msg.event_id)); setError(String(msg.message || 'Remote control input error')); } } catch {} };
      }
    } catch (e) { setError(e instanceof Error ? e.message : 'Failed to start session'); setStatus('Failed'); } finally { setBusy(false); }
  }
  function stopSession() { releasePressedKeys(); setClipboardEnabled(false); setRemoteClipboardText(null); inputWsRef.current?.close(); inputWsRef.current = null; wsRef.current?.close(); wsRef.current = null; setSessionId(null); setStatus('Disconnected'); setHasFrame(false); setInputLatencyMs(null); pendingInputsRef.current.clear(); frameBusyRef.current = false; }
  function sendTerm() { const cmd = termInput.trim(); if (!cmd) return; sendInput({ type: 'command', command: cmd }); setTermLog((prev) => prev + `\n> ${cmd}\n`); setTermInput(''); }
  function canvasCoords(e: React.MouseEvent<HTMLCanvasElement>) { const canvas = canvasRef.current; if (!canvas) return { x: 0, y: 0 }; const rect = canvas.getBoundingClientRect(); if (rect.width <= 0 || rect.height <= 0) return { x: 0, y: 0 }; const localX = Math.max(0, Math.min(rect.width, e.clientX - rect.left)); const localY = Math.max(0, Math.min(rect.height, e.clientY - rect.top)); return { x: Number((localX / rect.width).toFixed(6)), y: Number((localY / rect.height).toFixed(6)) }; }
  function onCanvasMouseDown(e: React.MouseEvent<HTMLCanvasElement>) {
    // preventDefault() suppresses the browser's normal focus-on-mousedown behaviour.
    // Explicitly focus the canvas so its keydown/keyup handlers receive remote input.
    e.currentTarget.focus({ preventScroll: true });
    e.preventDefault();
    const { x, y } = canvasCoords(e);
    sendInput({ type: 'mousedown', x, y, button: mouseButtonName(e.button) });
  }
  function onCanvasMouseUp(e: React.MouseEvent<HTMLCanvasElement>) { e.preventDefault(); const { x, y } = canvasCoords(e); sendInput({ type: 'mouseup', x, y, button: mouseButtonName(e.button) }); }
  function onCanvasMouseMove(e: React.MouseEvent<HTMLCanvasElement>) { const now = Date.now(); if (now - lastMouseSentRef.current < 33) return; lastMouseSentRef.current = now; const { x, y } = canvasCoords(e); sendInput({ type: 'mousemove', x, y }); }
  function onCanvasWheel(e: React.WheelEvent<HTMLCanvasElement>) { e.preventDefault(); const { x, y } = canvasCoords(e); sendInput({ type: 'wheel', x, y, delta_x: e.deltaX, delta_y: e.deltaY }); }
  function onCanvasKeyDown(e: React.KeyboardEvent<HTMLCanvasElement>) { e.preventDefault(); if (!pressedKeysRef.current.has(e.code)) pressedKeysRef.current.set(e.code, { key: e.key, code: e.code }); sendInput({ type: 'keydown', key: e.key, code: e.code }); }
  function onCanvasKeyUp(e: React.KeyboardEvent<HTMLCanvasElement>) { e.preventDefault(); pressedKeysRef.current.delete(e.code); sendInput({ type: 'keyup', key: e.key, code: e.code }); }

  if (mfaBlocked) return <MfaRequiredPanel />; 

  return (
    <div className="flex h-full min-h-[70vh] flex-col gap-3 p-4 text-zinc-200">
      <div className="flex flex-wrap items-center gap-2">
        <Monitor className="h-5 w-5 text-indigo-400" />
        <h1 className="text-lg font-semibold">Remote Access</h1>
        <span className="text-xs text-zinc-500">{status}</span>
        {inputLatencyMs != null && <span className="text-xs text-emerald-400">{inputLatencyMs} ms</span>}
      </div>
      {error && <div className="rounded-lg border border-red-500/40 bg-red-950/40 px-3 py-2 text-sm text-red-200">{error}</div>}
      <div className="flex flex-wrap items-center gap-2">
        <select className="rounded-lg border border-zinc-700 bg-zinc-900 px-3 py-2 text-sm" value={agentId} onChange={(e) => setAgentId(e.target.value)}>
          <option value="">Select device…</option>
          {devices.map((d) => { const id = deviceAgentId(d); return <option key={id} value={id}>{d.hostname || d.name || id} {d.agent_version ? `(v${d.agent_version})` : ''}</option>; })}
        </select>
        <select className="rounded-lg border border-zinc-700 bg-zinc-900 px-3 py-2 text-sm" value={mode} onChange={(e) => setMode(e.target.value as 'desktop' | 'terminal')}>
          <option value="desktop">Desktop</option>
          <option value="terminal">Terminal</option>
        </select>
        {mode === 'terminal' && (
          <select className="rounded-lg border border-zinc-700 bg-zinc-900 px-3 py-2 text-sm" value={shell} onChange={(e) => setShell(e.target.value)}>
            <option value="powershell">PowerShell</option>
            <option value="cmd">CMD</option>
          </select>
        )}
        {mode === 'desktop' && monitors.length > 1 && (
          <label className="inline-flex items-center gap-2 text-xs text-zinc-400">
            Screen
            <select
              aria-label="Remote screen"
              className="rounded-lg border border-zinc-700 bg-zinc-900 px-3 py-2 text-sm text-zinc-200"
              value={monitorIndex}
              onChange={(e) => {
                const nextIndex = Number(e.target.value);
                setMonitorIndex(nextIndex);
                if (sessionId) {
                  stopSession();
                  setStatus('Screen changed — reconnect to view the selected display.');
                }
              }}
            >
              <option value={-1}>All displays</option>
              {monitors.map((monitor) => (
                <option key={monitor.index} value={monitor.index}>
                  {monitor.name}{monitor.primary ? ' (Primary)' : ''} · {monitor.width}×{monitor.height}
                </option>
              ))}
            </select>
          </label>
        )}
        <button type="button" onClick={() => void loadDevices()} className="inline-flex items-center gap-1 rounded-lg border border-zinc-700 px-3 py-2 text-sm hover:bg-zinc-800"><RefreshCw className="h-4 w-4" /> Refresh</button>
        {!sessionId ? (
          <button type="button" disabled={busy || !agentId} onClick={() => void startSession()} className="inline-flex items-center gap-1 rounded-lg bg-indigo-600 px-3 py-2 text-sm font-medium text-white disabled:opacity-40">{busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Wifi className="h-4 w-4" />} Connect</button>
        ) : (
          <button type="button" onClick={stopSession} className="inline-flex items-center gap-1 rounded-lg border border-red-500/50 px-3 py-2 text-sm text-red-300 hover:bg-red-950/40"><XCircle className="h-4 w-4" /> Disconnect</button>
        )}
        {mode === 'desktop' && remoteDesktopCompatible === false && (
          <span className="text-xs text-amber-400">Agent v{selectedAgentVersion || '?'} — upgrade to {MIN_REMOTE_DESKTOP_AGENT_VERSION}+ for best remote desktop</span>
        )}
      </div>
      {mode === 'desktop' && sessionId && (
        <div className="flex flex-wrap items-center gap-2 rounded-lg border border-zinc-800 bg-zinc-950/70 px-3 py-2">
          <span className="text-xs font-medium text-zinc-300">Clipboard</span>
          <button
            type="button"
            disabled={!desktopCapabilities.includes('clipboard_text_v1') || !wsRef.current || wsRef.current.readyState !== WebSocket.OPEN}
            onClick={() => setClipboardPermission(!clipboardEnabled)}
            className="rounded-md border border-zinc-700 px-3 py-1.5 text-xs text-zinc-200 disabled:opacity-40"
          >
            {clipboardEnabled ? 'Disable sync' : 'Enable sync'}
          </button>
          <button
            type="button"
            disabled={!clipboardEnabled}
            onClick={() => void sendLocalClipboard()}
            className="rounded-md border border-zinc-700 px-3 py-1.5 text-xs text-zinc-200 disabled:opacity-40"
            title="Read this browser's clipboard and send its text to the remote Windows clipboard"
          >
            Paste local text to remote
          </button>
          <button
            type="button"
            disabled={!clipboardEnabled}
            onClick={() => sendClipboardMessage('clipboard_get')}
            className="rounded-md border border-zinc-700 px-3 py-1.5 text-xs text-zinc-200 disabled:opacity-40"
          >
            Read remote clipboard
          </button>
          <button
            type="button"
            disabled={remoteClipboardText === null}
            onClick={() => void copyRemoteClipboard()}
            className="rounded-md border border-zinc-700 px-3 py-1.5 text-xs text-zinc-200 disabled:opacity-40"
          >
            Copy remote text
          </button>
          <span role="status" aria-live="polite" className="min-w-0 text-xs text-zinc-400">{clipboardStatus}</span>
        </div>
      )}
      {mode === 'desktop' ? (
        <div className="relative flex min-h-[480px] flex-1 items-center justify-center overflow-hidden rounded-xl border border-zinc-800 bg-black">
          {!hasFrame && <div className="absolute inset-0 flex items-center justify-center text-zinc-500">{sessionId ? 'Waiting for video frames…' : 'Not connected'}</div>}
          <canvas
            ref={canvasRef}
            tabIndex={0}
            className={fitMode === 'width' ? 'max-h-full w-full outline-none' : 'max-h-full max-w-full object-contain outline-none'}
            onMouseDown={onCanvasMouseDown}
            onMouseUp={onCanvasMouseUp}
            onMouseMove={onCanvasMouseMove}
            onWheel={onCanvasWheel}
            onKeyDown={onCanvasKeyDown}
            onKeyUp={onCanvasKeyUp}
            onBlur={releasePressedKeys}
            onContextMenu={(e) => e.preventDefault()}
          />
        </div>
      ) : (
        <div className="flex min-h-[480px] flex-1 flex-col rounded-xl border border-zinc-800 bg-zinc-950">
          <pre className="flex-1 overflow-auto p-3 font-mono text-xs text-emerald-300/90 whitespace-pre-wrap">{termLog || 'Terminal output will appear here.'}</pre>
          <div className="flex border-t border-zinc-800">
            <input className="flex-1 bg-transparent px-3 py-2 font-mono text-sm outline-none" value={termInput} onChange={(e) => setTermInput(e.target.value)} onKeyDown={(e) => { if (e.key === 'Enter') sendTerm(); }} placeholder="Command…" disabled={!sessionId} />
            <button type="button" onClick={sendTerm} disabled={!sessionId} className="px-4 text-sm font-medium text-indigo-300 hover:text-white disabled:opacity-40">Send</button>
          </div>
        </div>
      )}
    </div>
  );
}
