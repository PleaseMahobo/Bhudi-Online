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
    // Drop frames while a previous decode/paint is still in flight — prevents multi-second backlog.
    if (frameBusyRef.current) return;
    frameBusyRef.current = true;
    const img = new Image();
    img.onload = () => {
      try {
        if (frameSeq < latestFrameRef.current) return; // a newer frame arrived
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
        frameBusyRef.current = false;
      }
    };
    img.onerror = () => { frameBusyRef.current = false; };
    img.src = b64.startsWith('data:') ? b64 : `data:image/jpeg;base64,${b64}`;
  }
  async function startSession() {
    if (mfaBlocked) { setError('Enable MFA at /mfa/setup before remote access.'); return; }
    if (!agentId) { setError('Select a device / agent first.'); return; }
    setBusy(true); setError(''); setStatus('Queueing session…'); setHasFrame(false); setTermLog(''); setInputLatencyMs(null); setDesktopCapabilities([]); inputSeqRef.current = 0; pendingInputsRef.current.clear(); frameBusyRef.current = false; latestFrameRef.current = 0; inputWsRef.current?.close(); wsRef.current?.close();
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
      ws.onopen = () => setStatus(mode === 'desktop' ? 'Video connected — waiting for agent' : 'Connected — waiting for agent'); ws.onerror = () => setError("Remote desktop stream failed to connect. Check the agent connection and session authorization."); ws.onclose = () => { if (wsRef.current === ws) setStatus('Disconnected'); };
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
  function onCanvasMouseDown(e: React.MouseEvent<HTMLCanvasElement>) { e.preventDefault(); e.currentTarget.focus(); const { x, y } = canvasCoords(e); sendInput({ type: 'mousedown', button: mouseButtonName(e.button), x, y }); }
  function onCanvasMouseUp(e: React.MouseEvent<HTMLCanvasElement>) { e.preventDefault(); const { x, y } = canvasCoords(e); sendInput({ type: 'mouseup', button: mouseButtonName(e.button), x, y }); }
  function onCanvasClick(e: React.MouseEvent<HTMLCanvasElement>) { e.preventDefault(); }
  function onCanvasMouseMove(e: React.MouseEvent<HTMLCanvasElement>) { const now = Date.now(); if (now - lastMouseSentRef.current < 40) return; lastMouseSentRef.current = now; const { x, y } = canvasCoords(e); sendInput({ type: 'mousemove', x, y }); }
  function onCanvasWheel(e: React.WheelEvent<HTMLCanvasElement>) { e.preventDefault(); const { x, y } = canvasCoords(e); sendInput({ type: 'wheel', x, y, deltaY: e.deltaY }); }
  function onCanvasKeyDown(e: React.KeyboardEvent<HTMLCanvasElement>) { e.preventDefault(); if (e.repeat || pressedKeysRef.current.has(e.code)) return; const item = { key: e.key, code: e.code }; pressedKeysRef.current.set(e.code, item); if (!sendInput({ type: 'keydown', key: e.key, code: e.code, ctrlKey: e.ctrlKey, altKey: e.altKey, shiftKey: e.shiftKey, metaKey: e.metaKey })) pressedKeysRef.current.delete(e.code); }
  function onCanvasKeyUp(e: React.KeyboardEvent<HTMLCanvasElement>) { e.preventDefault(); if (sendInput({ type: 'keyup', key: e.key, code: e.code, ctrlKey: e.ctrlKey, altKey: e.altKey, shiftKey: e.shiftKey, metaKey: e.metaKey })) pressedKeysRef.current.delete(e.code); }

  return (<div className="space-y-4">
    {mfaBlocked && <MfaRequiredPanel title="Remote access locked" />}
    <div className="flex flex-wrap items-end gap-3 rounded-2xl border border-slate-200 bg-white p-4 shadow-sm">
      <div className="min-w-[220px] flex-1"><label className="mb-1 block text-xs font-medium text-slate-500">Device / agent</label><select value={agentId} onChange={(e) => setAgentId(e.target.value)} className="w-full rounded-xl border border-slate-200 px-3 py-2 text-sm" disabled={mfaBlocked}><option value="">Select device…</option>{devices.map((d) => { const id = deviceAgentId(d); const label = d.hostname || d.name || id; return <option key={id} value={id}>{label} ({d.status || 'unknown'})</option>; })}</select></div>
      <div className="flex gap-2"><button type="button" onClick={() => setMode('desktop')} disabled={mfaBlocked} className={'inline-flex items-center gap-1 rounded-xl px-3 py-2 text-sm font-medium ' + (mode === 'desktop' ? 'bg-indigo-600 text-white' : 'bg-slate-100 text-slate-700') + (mfaBlocked ? ' opacity-50' : '')}><Monitor className="h-4 w-4" /> Desktop</button><button type="button" onClick={() => setMode('terminal')} disabled={mfaBlocked} className={'inline-flex items-center gap-1 rounded-xl px-3 py-2 text-sm font-medium ' + (mode === 'terminal' ? 'bg-indigo-600 text-white' : 'bg-slate-100 text-slate-700') + (mfaBlocked ? ' opacity-50' : '')}><Terminal className="h-4 w-4" /> Terminal</button></div>
      {mode === 'desktop' && <div><label className="mb-1 block text-xs font-medium text-slate-500">Display</label><select value={monitorIndex} onChange={(e) => setMonitorIndex(Number(e.target.value))} className="rounded-xl border border-slate-200 px-3 py-2 text-sm" disabled={mfaBlocked}><option value={-1}>All displays (extended)</option>{monitors.length === 0 ? <option value={0}>Primary / Display 1</option> : monitors.map((m) => <option key={m.index} value={m.index}>{m.name || `Display ${m.index + 1}`}{m.primary ? ' ★' : ''} {m.width}×{m.height}</option>)}</select></div>}
      {mode === 'terminal' && <div><label className="mb-1 block text-xs font-medium text-slate-500">Shell</label><select value={shell} onChange={(e) => setShell(e.target.value)} className="rounded-xl border border-slate-200 px-3 py-2 text-sm" disabled={mfaBlocked}><option value="powershell">PowerShell</option><option value="cmd">CMD</option><option value="bash">bash</option></select></div>}
      <div className="flex gap-2">{!sessionId ? <button type="button" onClick={() => void startSession()} disabled={busy || !agentId || mfaBlocked} className="inline-flex items-center gap-2 rounded-xl bg-indigo-600 px-4 py-2 text-sm font-semibold text-white hover:bg-indigo-500 disabled:opacity-50">{busy ? <Loader2 className="h-4 w-4 animate-spin" /> : <Wifi className="h-4 w-4" />}Connect</button> : <button type="button" onClick={stopSession} className="inline-flex items-center gap-2 rounded-xl border border-slate-200 px-4 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50">Disconnect</button>}<button type="button" onClick={() => void loadDevices()} className="inline-flex items-center gap-1 rounded-xl border border-slate-200 px-3 py-2 text-sm text-slate-600"><RefreshCw className="h-4 w-4" /></button></div>
    </div>
    <div className="flex flex-wrap items-center gap-3 text-sm"><span className="inline-flex items-center gap-1.5 text-slate-600"><Wifi className="h-4 w-4" />Status: <strong>{status}</strong>{sessionId ? <span className="font-mono text-xs text-slate-400">session {sessionId.slice(0, 8)}…</span> : null}</span>{inputLatencyMs !== null && <span className="inline-flex items-center rounded-full border border-slate-200 bg-slate-50 px-2.5 py-1 text-xs font-medium text-slate-600">Input → next frame: {inputLatencyMs} ms</span>}{agentId ? <span className={'inline-flex items-center rounded-full border px-2.5 py-1 text-xs font-medium ' + (remoteDesktopCompatible === true ? 'border-emerald-200 bg-emerald-50 text-emerald-700' : remoteDesktopCompatible === false ? 'border-amber-200 bg-amber-50 text-amber-700' : 'border-slate-200 bg-slate-50 text-slate-600')}>Agent v{selectedAgentVersion || 'unknown'} · {remoteDesktopCompatible === true ? 'Remote desktop compatible' : remoteDesktopCompatible === false ? `Update required (minimum v${MIN_REMOTE_DESKTOP_AGENT_VERSION})` : 'Compatibility unknown'}</span> : null}{error ? <span className="inline-flex items-center gap-1 text-red-600"><XCircle className="h-4 w-4" />{error}</span> : null}</div>
    {mode === 'desktop' && sessionId && <section className="rounded-xl border border-slate-200 bg-white p-3 space-y-2">
      <label className="flex items-center gap-2 text-sm font-medium text-slate-700"><input type="checkbox" checked={clipboardEnabled} disabled={!desktopCapabilities.includes("clipboard_text_v1")} onChange={(e) => setClipboardPermission(e.target.checked)} /> Enable plain-text clipboard for this session</label>
      {!desktopCapabilities.includes("clipboard_text_v1") && <p className="text-xs text-amber-700">Agent upgrade required: install Bhudi Agent 2.2.15 or later and reconnect.</p>}
      {clipboardEnabled && <div className="flex flex-wrap gap-2">
        <button type="button" onClick={() => void sendLocalClipboard()} className="rounded-lg bg-indigo-600 px-3 py-2 text-xs font-semibold text-white">Send this device’s clipboard</button>
        <button type="button" onClick={() => sendClipboardMessage('clipboard_get')} className="rounded-lg border border-slate-300 px-3 py-2 text-xs font-semibold text-slate-700">Read remote clipboard</button>
        {remoteClipboardText !== null && <button type="button" onClick={() => void copyRemoteClipboard()} className="rounded-lg border border-slate-300 px-3 py-2 text-xs font-semibold text-slate-700">Copy remote text</button>}
      </div>}
      <p className="text-xs text-slate-600" aria-live="polite">{clipboardStatus}</p>
      <p className="text-[11px] text-slate-500">Text only · 64 KiB maximum · no clipboard contents are written to session history.</p>
    </section>}
    {mode === 'desktop' && <div className="overflow-hidden rounded-2xl border border-slate-800 bg-slate-950 shadow-sm"><div className="flex items-center justify-between border-b border-white/10 px-3 py-2 text-xs text-slate-300"><span>Remote desktop</span><div className="flex items-center gap-2"><button type="button" onClick={() => setFitMode('contain')} className={'rounded px-2 py-1 ' + (fitMode === 'contain' ? 'bg-white/15 text-white' : 'hover:bg-white/10')}>Fit page</button><button type="button" onClick={() => setFitMode('width')} className={'rounded px-2 py-1 ' + (fitMode === 'width' ? 'bg-white/15 text-white' : 'hover:bg-white/10')}>Fit width</button><button type="button" onClick={() => { const el = canvasRef.current?.parentElement; if (el?.requestFullscreen) void el.requestFullscreen(); }} className="rounded px-2 py-1 hover:bg-white/10">Fullscreen</button></div></div><div className={'relative flex bg-black p-2 ' + (fitMode === 'contain' ? 'max-h-[min(80vh,900px)] items-center justify-center overflow-auto' : 'items-start justify-center overflow-auto')}><canvas ref={canvasRef} tabIndex={0} onMouseDown={onCanvasMouseDown} onMouseUp={onCanvasMouseUp} onClick={onCanvasClick} onMouseMove={onCanvasMouseMove} onWheel={onCanvasWheel} onKeyDown={onCanvasKeyDown} onKeyUp={onCanvasKeyUp} onContextMenu={(e) => e.preventDefault()} style={{ display: 'block', width: fitMode === 'width' ? '100%' : 'auto', maxWidth: '100%', maxHeight: fitMode === 'contain' ? 'min(80vh, 880px)' : undefined, height: 'auto', cursor: 'crosshair', userSelect: 'none', touchAction: 'none' }} className="outline-none focus:ring-2 focus:ring-indigo-500" />{!hasFrame && <p className="pointer-events-none absolute text-sm text-slate-500">No frames yet — {selectedAgentVersion ? remoteDesktopCompatible === true ? `waiting for frames from agent v${selectedAgentVersion} (compatible)` : `agent v${selectedAgentVersion} needs v${MIN_REMOTE_DESKTOP_AGENT_VERSION}+ for remote desktop` : 'waiting for agent version and remote desktop frames'}.</p>}</div><p className="border-t border-white/10 px-3 py-1.5 text-[11px] text-slate-500">Click the screen to focus, then click/drag/type. Default is the full extended desktop (all monitors). Pick a single display and reconnect to zoom that monitor.</p></div>}
    {mode === 'terminal' && <div className="overflow-hidden rounded-2xl border border-slate-200 bg-slate-950 shadow-sm"><pre className="max-h-[420px] min-h-[280px] overflow-auto p-4 font-mono text-[12px] text-emerald-300">{termLog || 'Terminal output will appear here…'}</pre><div className="flex border-t border-white/10"><input value={termInput} onChange={(e) => setTermInput(e.target.value)} onKeyDown={(e) => e.key === 'Enter' && sendTerm()} placeholder="Type a command…" className="flex-1 bg-transparent px-3 py-2 font-mono text-sm text-white outline-none" disabled={!sessionId} /><button type="button" onClick={sendTerm} disabled={!sessionId} className="px-4 text-sm font-medium text-indigo-300 hover:text-white disabled:opacity-40">Send</button></div></div>}
  </div>);
}
