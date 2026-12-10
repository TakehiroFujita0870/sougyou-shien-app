import test from 'node:test';
import assert from 'node:assert/strict';
import { handleProbe, OWNER_ID, syntheticBody } from './handler.mjs';

const request = (body, token = 'probe_token') => new Request('https://example.com/probe', {
  method: 'POST', headers: token ? { authorization: `Bearer ${token}` } : {},
  body: typeof body === 'string' ? body : JSON.stringify(body),
});
const owner = async () => Response.json({ id: OWNER_ID });
test('unauthenticated and wrong owner never reach the database', async () => {
  const store = () => assert.fail('database reached');
  assert.equal((await handleProbe(request({}, ''), { fetcher: owner, store })).status, 401);
  assert.equal((await handleProbe(request({}), {
    fetcher: async () => Response.json({ id: 1 }), store,
  })).status, 403);
});
test('reject arbitrary text, extra keys, invalid identifiers and oversized bodies', async () => {
  for (const body of [{ action: 'save', nonce: 'lowercase' },
    { action: 'save', nonce: 'VALID-1', markdown: 'private' },
    { action: 'save', nonce: 'VALID-1\n' },
    { action: 'delete', nonce: 'VALID-1' }, null, [], 'not json', 'x'.repeat(257)]) {
    const result = await handleProbe(request(body), {
      fetcher: owner, store: () => assert.fail('database reached'),
    });
    assert.ok([400, 413].includes(result.status));
  }
});
test('bounded save/read dispatch and cache exclusion', async () => {
  for (const action of ['save', 'read']) {
    const response = await handleProbe(request({ action, nonce: 'VALID-1' }), {
      fetcher: owner, store: async (received, nonce) => {
        assert.equal(received, action); assert.equal(nonce, 'VALID-1');
        return { found: true, record: { markdown: syntheticBody(nonce), revision: 1 } };
      },
    });
    assert.equal(response.status, 200);
    assert.equal(response.headers.get('cache-control'), 'no-store');
    assert.equal((await response.json()).record.revision, 1);
  }
});
test('network and database failures never expose secret or exception text', async () => {
  for (const deps of [{ fetcher: async () => { throw new Error('private'); } },
    { fetcher: owner, store: async () => { throw new Error('private'); } }]) {
    const response = await handleProbe(request({ action: 'save', nonce: 'VALID-1' }), deps);
    assert.equal(response.status, 503);
    assert.equal((await response.text()).includes('private'), false);
  }
});
test('GitHub expiry and outage remain distinguishable', async () => {
  for (const [upstream, expected] of [[401, 401], [403, 403], [429, 503], [500, 503]]) {
    const result = await handleProbe(request({ action: 'read', nonce: 'VALID-1' }), {
      fetcher: async () => new Response('', { status: upstream }),
      store: () => assert.fail('database reached'),
    });
    assert.equal(result.status, expected);
  }
});
