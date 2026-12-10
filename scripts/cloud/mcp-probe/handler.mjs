export const OWNER_ID = 193402234;
export const NONCE = /^[A-Z0-9-]{6,32}$/;
export const syntheticBody = (nonce) => `# Nebulaクラウド接続試験\n\n架空メモ ${nonce}。実在の個人情報は含みません。`;

const json = (status, body) => Response.json(body, {
  status, headers: { 'Cache-Control': 'no-store' },
});

// No request/token/body logging. Dependencies are injected for rejection-path tests.
export async function handleProbe(request, { fetcher = fetch, store }) {
  if (request.method === 'GET' && new URL(request.url).pathname.endsWith('/health')) {
    return json(200, { status: 'protected-synthetic-probe' });
  }
  if (request.method !== 'POST') return json(405, { error: 'method_not_allowed' });
  const authorization = request.headers.get('authorization') ?? '';
  if (!/^Bearer [A-Za-z0-9_]+$/.test(authorization) || authorization.length > 256) {
    return json(401, { error: 'unauthorized' });
  }
  try {
    const identity = await fetcher('https://api.github.com/user', {
      headers: { Authorization: authorization, Accept: 'application/vnd.github+json',
        'User-Agent': 'Nebula-Synthetic-Probe', 'X-GitHub-Api-Version': '2022-11-28' },
      redirect: 'error', signal: AbortSignal.timeout(8000),
    });
    if (identity.status === 401) return json(401, { error: 'unauthorized' });
    if (identity.status === 429 || identity.status >= 500) return json(503, { error: 'probe_unavailable' });
    if (!identity.ok || (await identity.json()).id !== OWNER_ID) {
      return json(403, { error: 'forbidden' });
    }
    // Cap the body before parsing, including chunked requests.
    const reader = request.body?.getReader();
    if (!reader) return json(400, { error: 'invalid_request' });
    const parts = []; let size = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.length;
      if (size > 256) { await reader.cancel(); return json(413, { error: 'too_large' }); }
      parts.push(value);
    }
    const bytes = new Uint8Array(size); let offset = 0;
    for (const part of parts) { bytes.set(part, offset); offset += part.length; }
    let input;
    try { input = JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes)); }
    catch { return json(400, { error: 'invalid_request' }); }
    if (!input || Array.isArray(input) || Object.keys(input).sort().join(',') !== 'action,nonce'
      || !['save', 'read'].includes(input.action) || typeof input.nonce !== 'string'
      || input.nonce.trim() !== input.nonce || !NONCE.test(input.nonce)) {
      return json(400, { error: 'invalid_request' });
    }
    const result = await store(input.action, input.nonce);
    return json(200, { nonce: input.nonce, ...result });
  } catch { return json(503, { error: 'probe_unavailable' }); }
}
