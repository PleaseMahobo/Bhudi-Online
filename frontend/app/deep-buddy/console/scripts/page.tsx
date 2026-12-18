'use client';

import { useCallback, useEffect, useMemo, useState } from 'react';
import { getDevices } from '@/lib/api';
import MfaRequiredPanel from '@/shared/components/MfaRequiredPanel';
import { useMfaGate } from '@/shared/hooks/useMfaGate';

type Device = {
  id: string;
  device_id?: string;
  hostname?: string;
  name?: string;
  status?: string;
  agent_version?: string;
};
type ScriptRun = {
  id: string;
  command_id?: string;
  agent_id?: string;
  command_type?: string;
  status: string;
  queued_at?: string;
  stdout?: string | null;
  stderr?: string | null;
  exit_code?: number | null;
  result?: Record<string, unknown> | null;
};
type Template = { name: string; shell: string; description: string; content: string };

const TEMPLATES: Template[] = [
  {
    name: 'Windows system summary',
    shell: 'powershell',
    description: 'Read-only operating system, uptime, and disk summary.',
    content: "$os = Get-CimInstance Win32_OperatingSystem\n$os | Select-Object Caption, Version, LastBootUpTime\nGet-Volume | Select-Object DriveLetter, FileSystemLabel, SizeRemaining, Size",
  },
  {
    name: 'Windows service health',
    shell: 'powershell',
    description: 'List automatic services that are not running.',
    content: "Get-Service | Where-Object { $_.StartType -eq 'Automatic' -and $_.Status -ne 'Running' } | Select-Object Name, DisplayName, Status",
  },
  {
    name: 'Linux system summary',
    shell: 'bash',
    description: 'Read-only host, uptime, disk, and memory summary.',
    content: "hostnamectl\nuptime\ndf -h\nfree -h",
  },
  {
    name: 'macOS system summary',
    shell: 'bash',
    description: 'Read-only host, uptime, disk, and memory summary.',
    content: "sw_vers\nhostname\nuptime\ndf -h",
  },
];

const TERMINAL = new Set(['completed', 'success', 'failed', 'timed_out', 'cancelled', 'error']);
const API = '/api/v1';

function agentIdFor(device: Device) {
  return String(device.device_id || device.id || '');
}
function deviceName(device: Device) {
  return device.hostname || device.name || device.id;
}

export default function ScriptsPage() {
  const { blocked: mfaBlocked } = useMfaGate();
  const [devices, setDevices] = useState<Device[]>([]);
  const [deviceId, setDeviceId] = useState('');
  const [scriptName, setScriptName] = useState('Untitled script');
  const [shell, setShell] = useState('powershell');
  const [content, setContent] = useState('');
  const [timeoutSeconds, setTimeoutSeconds] = useState(300);
  const [runs, setRuns] = useState<ScriptRun[]>([]);
  const [selectedRun, setSelectedRun] = useState<ScriptRun | null>(null);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  const selectedDevice = useMemo(
    () => devices.find((device) => agentIdFor(device) === deviceId),
    [devices, deviceId],
  );

  const loadDevices = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const rows = await getDevices();
      const available = Array.isArray(rows) ? rows as Device[] : [];
      setDevices(available);
      if (!deviceId && available.length === 1) setDeviceId(agentIdFor(available[0]));
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not load managed devices.');
    } finally {
      setLoading(false);
    }
  }, [deviceId]);

  const loadHistory = useCallback(async (targetId: string) => {
    if (!targetId) {
      setRuns([]);
      return;
    }
    try {
      const response = await fetch(`${API}/runtime/agents/${encodeURIComponent(targetId)}/commands`, {
        credentials: 'include', cache: 'no-store', headers: { Accept: 'application/json' },
      });
      if (!response.ok) throw new Error(`History request failed (${response.status})`);
      const data = await response.json();
      const items = Array.isArray(data.commands) ? data.commands : [];
      setRuns(items.filter((item: ScriptRun) => item.command_type === 'remote_script'));
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not load script history.');
    }
  }, []);

  useEffect(() => { void loadDevices(); }, [loadDevices]);
  useEffect(() => { void loadHistory(deviceId); }, [deviceId, loadHistory]);

  function applyTemplate(template: Template) {
    setScriptName(template.name);
    setShell(template.shell);
    setContent(template.content);
    setError('');
    setNotice(`Loaded "${template.name}". Review it before running.`);
  }

  async function refreshRun(agentId: string, commandId: string) {
    for (let attempt = 0; attempt < 60; attempt += 1) {
      await new Promise((resolve) => window.setTimeout(resolve, 2000));
      try {
        const response = await fetch(
          `${API}/runtime/agents/${encodeURIComponent(agentId)}/commands/${encodeURIComponent(commandId)}`,
          { credentials: 'include', cache: 'no-store', headers: { Accept: 'application/json' } },
        );
        if (!response.ok) continue;
        const item = await response.json() as ScriptRun;
        setSelectedRun(item);
        setRuns((previous) => [item, ...previous.filter((run) => run.id !== item.id)]);
        if (TERMINAL.has(String(item.status).toLowerCase())) return;
      } catch {
        // Keep polling through transient network interruptions.
      }
    }
    setNotice('The script is still running or the endpoint has not checked in. Refresh history to check again.');
  }

  async function runScript() {
    if (mfaBlocked) {
      setError('MFA is required before running scripts.');
      return;
    }
    if (!deviceId) {
      setError('Select a target device.');
      return;
    }
    if (!scriptName.trim() || !content.trim()) {
      setError('Enter a script name and script content.');
      return;
    }
    if (!window.confirm(`Run "${scriptName.trim()}" on ${selectedDevice ? deviceName(selectedDevice) : 'the selected endpoint'}? Review the script carefully before confirming.`)) return;

    setBusy(true);
    setError('');
    setNotice('Submitting script to the authenticated agent command queue…');
    setSelectedRun(null);
    try {
      const response = await fetch(`${API}/commands`, {
        method: 'POST',
        credentials: 'include',
        cache: 'no-store',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify({
          agent_id: deviceId,
          command_type: 'remote_script',
          payload: { script: content, interpreter: shell, timeout_seconds: timeoutSeconds, script_name: scriptName.trim() },
          priority: 90,
          timeout_seconds: timeoutSeconds,
        }),
      });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        const detail = typeof data.detail === 'string' ? data.detail : data.message || `Script could not be queued (${response.status})`;
        throw new Error(detail);
      }
      const queued: ScriptRun = { id: String(data.id), command_id: String(data.id), agent_id: deviceId, command_type: 'remote_script', status: String(data.status || 'pending') };
      setSelectedRun(queued);
      setRuns((previous) => [queued, ...previous.filter((run) => run.id !== queued.id)]);
      setNotice('Script queued. Waiting for the agent to execute and return its output…');
      void refreshRun(deviceId, queued.id).then(() => loadHistory(deviceId));
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Script execution request failed.');
      setNotice('');
    } finally {
      setBusy(false);
    }
  }

  const currentRun = selectedRun || runs[0] || null;

  return (
    <div className="space-y-6">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-slate-900">Scripts & Automation</h1>
          <p className="mt-1 max-w-3xl text-sm text-slate-600">
            Prepare a PowerShell, Bash, SH, Python, or CMD script, target an enrolled endpoint, and track execution through the Bhudi agent command queue.
          </p>
        </div>
        <button type="button" onClick={() => { void loadDevices(); if (deviceId) void loadHistory(deviceId); }}
          className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm font-medium text-slate-700 hover:bg-slate-50">
          Refresh
        </button>
      </header>

      {mfaBlocked ? <MfaRequiredPanel title="Script execution requires MFA" /> : null}
      {error ? <div role="alert" className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-800">{error}</div> : null}
      {notice ? <div role="status" className="rounded-lg border border-blue-200 bg-blue-50 px-4 py-3 text-sm text-blue-800">{notice}</div> : null}

      <section className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
        <div className="mb-4 flex items-center justify-between gap-3">
          <h2 className="font-semibold text-slate-900">Script editor</h2>
          <span className="text-xs text-slate-500">Execution requires explicit confirmation</span>
        </div>
        <div className="grid gap-4 md:grid-cols-2">
          <label className="text-sm font-medium text-slate-700">
            Script name
            <input value={scriptName} onChange={(event) => setScriptName(event.target.value)} maxLength={255}
              className="mt-1.5 h-10 w-full rounded-lg border border-slate-200 px-3" />
          </label>
          <label className="text-sm font-medium text-slate-700">
            Target endpoint
            <select value={deviceId} onChange={(event) => setDeviceId(event.target.value)}
              className="mt-1.5 h-10 w-full rounded-lg border border-slate-200 bg-white px-3" disabled={loading}>
              <option value="">{loading ? 'Loading devices…' : 'Select a managed device'}</option>
              {devices.map((device) => <option key={agentIdFor(device)} value={agentIdFor(device)}>{deviceName(device)} · {device.status || 'unknown'}</option>)}
            </select>
          </label>
          <label className="text-sm font-medium text-slate-700">
            Interpreter
            <select value={shell} onChange={(event) => setShell(event.target.value)}
              className="mt-1.5 h-10 w-full rounded-lg border border-slate-200 bg-white px-3">
              <option value="powershell">PowerShell</option><option value="bash">Bash</option><option value="sh">SH</option>
              <option value="python">Python</option><option value="cmd">Windows CMD</option>
            </select>
          </label>
          <label className="text-sm font-medium text-slate-700">
            Timeout (seconds)
            <input type="number" min={5} max={7200} value={timeoutSeconds}
              onChange={(event) => setTimeoutSeconds(Math.max(5, Math.min(7200, Number(event.target.value) || 300)))}
              className="mt-1.5 h-10 w-full rounded-lg border border-slate-200 px-3" />
          </label>
        </div>
        <label className="mt-4 block text-sm font-medium text-slate-700">
          Script content
          <textarea value={content} onChange={(event) => setContent(event.target.value)} spellCheck={false}
            placeholder={shell === 'powershell' ? "Get-ComputerInfo | Select-Object CsName, WindowsProductName, OsVersion" : 'Enter script content…'}
            className="mt-1.5 min-h-[280px] w-full rounded-lg border border-slate-300 bg-slate-950 p-4 font-mono text-sm text-emerald-200 outline-none focus:border-indigo-500" />
        </label>
        <div className="mt-3 flex flex-wrap items-center justify-between gap-3">
          <span className="text-xs text-slate-500">{content.length.toLocaleString()} / 100,000 characters · Run only scripts you trust.</span>
          <button type="button" onClick={() => void runScript()} disabled={busy || mfaBlocked || !deviceId || !content.trim()}
            className="rounded-lg bg-indigo-600 px-5 py-2.5 text-sm font-semibold text-white hover:bg-indigo-500 disabled:cursor-not-allowed disabled:opacity-50">
            {busy ? 'Queueing…' : 'Run script'}
          </button>
        </div>
      </section>

      <section className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
        <h2 className="font-semibold text-slate-900">Starter scripts</h2>
        <p className="mt-1 text-sm text-slate-500">Read-only examples to help you get started. Review the code and target before execution.</p>
        <div className="mt-4 grid gap-3 md:grid-cols-2">
          {TEMPLATES.map((template) => (
            <button key={template.name} type="button" onClick={() => applyTemplate(template)}
              className="rounded-xl border border-slate-200 p-4 text-left hover:border-indigo-300 hover:bg-indigo-50/40">
              <span className="block text-sm font-semibold text-slate-800">{template.name}</span>
              <span className="mt-1 block text-xs text-slate-500">{template.description}</span>
              <span className="mt-2 block text-[11px] font-medium uppercase tracking-wide text-indigo-600">{template.shell}</span>
            </button>
          ))}
        </div>
      </section>

      <section className="rounded-2xl border border-slate-200 bg-white p-5 shadow-sm">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div><h2 className="font-semibold text-slate-900">Execution history</h2><p className="mt-1 text-xs text-slate-500">Recent remote-script commands for the selected endpoint.</p></div>
          <button type="button" onClick={() => void loadHistory(deviceId)} disabled={!deviceId}
            className="rounded-lg border border-slate-200 px-3 py-2 text-xs font-medium text-slate-700 disabled:opacity-40">Refresh history</button>
        </div>
        {!deviceId ? <p className="mt-4 text-sm text-slate-500">Select an endpoint to view its script history.</p> :
          runs.length === 0 ? <p className="mt-4 text-sm text-slate-500">No script executions found for this endpoint.</p> :
          <div className="mt-4 space-y-2">
            {runs.map((run) => (
              <button key={run.id} type="button" onClick={() => setSelectedRun(run)}
                className={'flex w-full flex-wrap items-center justify-between gap-2 rounded-lg border p-3 text-left ' + (currentRun?.id === run.id ? 'border-indigo-300 bg-indigo-50' : 'border-slate-200 hover:bg-slate-50')}>
                <span className="min-w-0"><span className="block truncate text-sm font-medium text-slate-800">Script run · {run.id.slice(0, 8)}</span>
                  <span className="block text-xs text-slate-500">{run.queued_at ? new Date(run.queued_at).toLocaleString() : 'Recent execution'}</span></span>
                <span className="rounded-full bg-slate-100 px-2.5 py-1 text-xs font-medium text-slate-700">{run.status}</span>
              </button>
            ))}
          </div>}
        {currentRun ? (
          <div className="mt-4 space-y-3 border-t border-slate-100 pt-4">
            <div className="flex flex-wrap items-center justify-between gap-2"><h3 className="text-sm font-semibold text-slate-800">Execution result</h3>
              <span className="text-xs text-slate-500">Exit code: {currentRun.exit_code == null ? 'pending' : currentRun.exit_code}</span></div>
            <div><p className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-500">Standard output</p>
              <pre className="max-h-72 overflow-auto whitespace-pre-wrap rounded-lg bg-slate-950 p-3 text-xs text-emerald-200">{currentRun.stdout || 'No standard output returned yet.'}</pre></div>
            <div><p className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-500">Standard error</p>
              <pre className="max-h-48 overflow-auto whitespace-pre-wrap rounded-lg bg-slate-950 p-3 text-xs text-rose-200">{currentRun.stderr || 'No standard error returned.'}</pre></div>
          </div>
        ) : null}
      </section>
    </div>
  );
}
