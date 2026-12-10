import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { Miniflare, Log, LogLevel, convertV4MiniflareOptions } from 'miniflare';

const config = JSON.parse(await readFile(new URL('../wrangler.jsonc', import.meta.url), 'utf8'));
async function requestMode(flags) {
  const runtime = new Miniflare(convertV4MiniflareOptions({ log: new Log(LogLevel.NONE), workers: [{
    name: 'redirect-regression', modules: true, compatibilityDate: config.compatibility_date,
    compatibilityFlags: flags,
    script: `export default {fetch() {
      try { return new Response(new Request('https://example.com', {redirect:'error'}).redirect); }
      catch { return new Response('unsupported', {status:400}); }
    }}`, }],
  }));
  try { const response = await runtime.dispatchFetch('http://localhost');
    return { status: response.status, body: await response.text() };
  } finally { await runtime.dispose(); }
}

test('actual Workers runtime rejects the original configuration and accepts the deployed fix', async () => {
  assert.deepEqual(await requestMode(config.compatibility_flags.filter(x => x !== 'fetch_redirect_error')),
    { status: 400, body: 'unsupported' });
  assert.deepEqual(await requestMode(config.compatibility_flags), { status: 200, body: 'error' });
});
