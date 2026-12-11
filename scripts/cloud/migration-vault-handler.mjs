const headers = { 'Cache-Control': 'no-store', 'Content-Type': 'application/octet-stream' };
const sha = async bytes => Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)), n => n.toString(16).padStart(2, '0')).join('');

export async function handleVault(request, config, store) {
  try {
    const expiresAt = Date.parse(config.expires_at);
    if (!Number.isFinite(expiresAt) || Date.now() >= expiresAt) return new Response(null, { status: 410 });
    const auth = request.headers.get('authorization') ?? '';
    if (!/^Bearer [a-f0-9]{64}$/.test(auth) || await sha(new TextEncoder().encode(auth.slice(7))) !== config.token_sha256)
      return new Response(null, { status: 401 });
    const id = new URL(request.url).searchParams.get('id');
    const expected = config.artifacts.find(item => item.id === id);
    if (!expected) return new Response(null, { status: 404 });
    if (request.method === 'POST') {
      if (request.headers.get('content-type') !== 'application/octet-stream' ||
          Number(request.headers.get('content-length')) !== expected.bytes || expected.bytes > 20000000)
        return new Response(null, { status: 400 });
      // Bound even chunked/misreported requests before buffering the full payload.
      const reader = request.body?.getReader();
      if (!reader) return new Response(null, { status: 400 });
      const chunks = []; let size = 0;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        size += value.length;
        if (size > expected.bytes) { await reader.cancel(); return new Response(null, { status: 413 }); }
        chunks.push(value);
      }
      const body = new Uint8Array(size); let offset = 0;
      for (const chunk of chunks) { body.set(chunk, offset); offset += chunk.length; }
      if (size !== expected.bytes || await sha(body) !== expected.sha256) return new Response(null, { status: 400 });
      await store('save', expected, body);
      return new Response(null, { status: 204, headers });
    }
    if (request.method !== 'GET') return new Response(null, { status: 405 });
    const body = await store('read', expected);
    if (!body) return new Response(null, { status: 404 });
    if (body.length !== expected.bytes || await sha(body) !== expected.sha256) throw new Error('integrity');
    return new Response(body, { headers });
  } catch { return new Response(null, { status: 503, headers }); }
}
