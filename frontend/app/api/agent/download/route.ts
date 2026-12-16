import { NextRequest, NextResponse } from 'next/server';

const RELEASE =
  'https://github.com/PleaseMahobo/Bhudi-Online/releases/download/agent-native-latest';
const BASE_SETUP = RELEASE + '/BhudiAgent-Setup-BASE.exe';
const MAGIC = Buffer.from('BHUDI_BOOTSTRAP_V1', 'utf8');
const BACKEND_URL = (
  process.env.API_BASE_URL ||
  process.env.NEXT_PUBLIC_API_URL ||
  'https://bhudi-online-production.up.railway.app'
)
  .replace(/\/$/, '')
  .replace(/\/api\/v1$/, '');

const STATIC_ASSETS: Record<string, { url: string }> = {
  linux: { url: RELEASE + '/bhudi-agent-linux-amd64' },
  'linux-amd64': { url: RELEASE + '/bhudi-agent-linux-amd64' },
  'linux-arm64': { url: RELEASE + '/bhudi-agent-linux-arm64' },
  macos: { url: RELEASE + '/bhudi-agent-darwin-arm64' },
  darwin: { url: RELEASE + '/bhudi-agent-darwin-arm64' },
  'darwin-arm64': { url: RELEASE + '/bhudi-agent-darwin-arm64' },
  'darwin-amd64': { url: RELEASE + '/bhudi-agent-darwin-amd64' },
  'macos-intel': { url: RELEASE + '/bhudi-agent-darwin-amd64' },
};

function authHeaders(req: NextRequest): Headers {
  const headers = new Headers({ Accept: 'application/json' });
  for (const name of ['authorization', 'cookie']) {
    const value = req.headers.get(name);
    if (value) headers.set(name, value);
  }
  return headers;
}

async function customerInstaller(req: NextRequest): Promise<NextResponse> {
  const tokenResponse = await fetch(`${BACKEND_URL}/api/v1/runtime/enrollment-token`, {
    method: 'POST',
    headers: authHeaders(req),
    cache: 'no-store',
  });
  if (!tokenResponse.ok) {
    const status = tokenResponse.status === 401 ? 401 : tokenResponse.status === 402 ? 402 : 502;
    const detail = await tokenResponse.text();
    return NextResponse.json(
      {
        error:
          status === 402
            ? 'Subscription required to download the agent'
            : 'Unable to create enrollment token',
        detail: detail.slice(0, 2000),
        billing_path: '/billing',
      },
      { status }
    );
  }

  const tokenData = (await tokenResponse.json()) as {
    token?: string;
    expires_at?: string | null;
    tenant_id?: string;
    reusable?: boolean;
  };
  if (
    typeof tokenData.token !== 'string' ||
    tokenData.token.length < 32 ||
    typeof tokenData.tenant_id !== 'string' ||
    tokenData.tenant_id.length === 0 ||
    tokenData.reusable !== true
  ) {
    return NextResponse.json({ error: 'Backend returned an invalid tenant enrollment credential' }, { status: 502 });
  }

  const baseResponse = await fetch(BASE_SETUP, { cache: 'no-store', redirect: 'follow' });
  if (!baseResponse.ok) {
    return NextResponse.json(
      { error: 'Published BhudiAgent-Setup base package is unavailable' },
      { status: 503 }
    );
  }

  const base = Buffer.from(await baseResponse.arrayBuffer());
  if (base.length < 1024 || base.subarray(-MAGIC.length).equals(MAGIC)) {
    return NextResponse.json({ error: 'Published installer base package failed validation' }, { status: 503 });
  }

  const payload = Buffer.from(
    JSON.stringify({
      server_url: BACKEND_URL,
      enrollment_token: tokenData.token,
      tenant_id: tokenData.tenant_id,
      expires_at: tokenData.expires_at ?? null,
      reusable: true,
    }),
    'utf8'
  );
  if (payload.length > 1024 * 1024) {
    return NextResponse.json({ error: 'Customer installer bootstrap is too large' }, { status: 500 });
  }

  const length = Buffer.alloc(8);
  length.writeBigUInt64LE(BigInt(payload.length));
  const output = Buffer.concat([base, payload, length, MAGIC]);

  return new NextResponse(output as unknown as BodyInit, {
    status: 200,
    headers: {
      'Content-Type': 'application/vnd.microsoft.portable-executable',
      'Content-Disposition': 'attachment; filename="BhudiAgent-Setup.exe"',
      'Cache-Control': 'private, no-store, no-cache, max-age=0, must-revalidate',
      Pragma: 'no-cache',
      'X-Bhudi-Installer': 'customer-multi-use',
      'X-Bhudi-Agent-Version': '2.2.16',
    },
  });
}

async function staticDownload(os: string): Promise<NextResponse> {
  // Windows MSI is intentionally not offered: the current MSI has no bootstrap
  // reader and would install an unbound agent. Do not silently serve a generic EXE.
  if (os === 'msi') {
    return NextResponse.json(
      { error: 'Customer-bound Windows installation currently requires the portal EXE installer.' },
      { status: 400 }
    );
  }
  const asset = STATIC_ASSETS[os];
  if (!asset) {
    return NextResponse.json({ error: 'Unsupported agent platform' }, { status: 400 });
  }
  return NextResponse.redirect(asset.url, 302);
}

export async function GET(req: NextRequest) {
  const os = (new URL(req.url).searchParams.get('os') || 'exe').toLowerCase();
  if (os === 'exe' || os === 'windows' || os === 'windows-exe') {
    return customerInstaller(req);
  }
  return staticDownload(os);
}
