import test from 'node:test';
import assert from 'node:assert/strict';
import { randomBytes } from 'node:crypto';
import { mkdtempSync, readFileSync, writeFileSync, chmodSync, mkdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { encrypt, decrypt, prepare, transfer } from './migration-vault.mjs';
import { handleVault } from './migration-vault-handler.mjs';
import { digest, transportParts } from './migration-vault.mjs';

test('encrypted backup roundtrips arbitrary bytes and rejects corruption and wrong key', () => {
  const body = Buffer.concat([Buffer.from('日本語本文'), randomBytes(1024)]);
  const key = randomBytes(32);
  const encrypted = encrypt(body, key);
  assert.deepEqual(decrypt(encrypted, key), body);
  assert.throws(() => decrypt(encrypted, randomBytes(32)));
  encrypted[encrypted.length - 1] ^= 1;
  assert.throws(() => decrypt(encrypted, key));
});
test('large ciphertext is split without changing any bytes or authentication tags', () => {
  const body = randomBytes(7184548);
  const parts = transportParts('artifact-5', body);
  assert.equal(parts.length, 4);
  assert.ok(parts.every(part => part.body.length <= 2000000));
  assert.deepEqual(parts.map(part => part.id), ['artifact-5-part-0', 'artifact-5-part-1', 'artifact-5-part-2', 'artifact-5-part-3']);
  assert.deepEqual(Buffer.concat(parts.map(part => part.body)), body);
});
test('prepare preserves source, protects key, returns no plaintext and cannot overwrite', () => {
  const dir = mkdtempSync(join(tmpdir(), 'nebula-vault-'));
  const file = join(dir, 'source'); writeFileSync(file, 'private original');
  const result = prepare(dir, [file]);
  assert.equal(result.artifacts.length, 1);
  assert.ok(!JSON.stringify(result).includes('private original'));
  assert.equal(readFileSync(file, 'utf8'), 'private original');
  assert.throws(() => prepare(dir, [file]));
});
test('rejects repositories, broad permissions and unapproved upload hosts', async () => {
  const dir = mkdtempSync(join(tmpdir(), 'nebula-vault-'));
  await assert.rejects(() => transfer(dir, 'http://localhost/functions/v1/nebula-migration-vault'));
  mkdirSync(join(dir, '.git'));
  assert.throws(() => prepare(dir, ['missing']));
  const broad = mkdtempSync(join(tmpdir(), 'nebula-vault-')); chmodSync(broad, 0o755);
  if (process.platform !== 'win32') assert.throws(() => prepare(broad, ['missing']));
});
test('receiver authenticates, binds exact bytes/hash/id, replays and downloads with no logs', async () => {
  const token = randomBytes(32).toString('hex');
  const body = encrypt(Buffer.from('private'), randomBytes(32));
  const config = { token_sha256: digest(token), expires_at: new Date(Date.now() + 60000).toISOString(),
    artifacts: [{ id: 'artifact-0', bytes: body.length, sha256: digest(body) }] };
  let stored; let calls = 0;
  const store = async (action, expected, bytes) => { calls++; if (action === 'save') stored ??= bytes; return stored; };
  const request = (method = 'POST', content = body, auth = `Bearer ${token}`, id = 'artifact-0') =>
    new Request(`https://example.test/?id=${id}`, { method, headers: { authorization: auth,
      'content-type': 'application/octet-stream', 'content-length': String(content.length) },
      ...(method === 'POST' ? { body: content } : {}) });
  assert.equal((await handleVault(request('POST', body, 'Bearer wrong'), config, store)).status, 401);
  assert.equal(calls, 0);
  assert.equal((await handleVault(request('POST', body, `Bearer ${token}`, 'artifact-9'), config, store)).status, 404);
  const wrong = Buffer.from(body); wrong[40] ^= 1;
  assert.equal((await handleVault(request('POST', wrong), config, store)).status, 400);
  assert.equal(calls, 0);
  for (let i = 0; i < 2; i++) assert.equal((await handleVault(request(), config, store)).status, 204);
  const restored = await handleVault(request('GET'), config, store);
  assert.deepEqual(Buffer.from(await restored.arrayBuffer()), body);
  assert.equal(restored.headers.get('cache-control'), 'no-store');
  assert.equal((await handleVault(request(), { ...config, expires_at: '2000-01-01T00:00:00Z' }, store)).status, 410);
  for (const expires_at of [undefined, '', 'garbage'])
    assert.equal((await handleVault(request(), { ...config, expires_at }, store)).status, 410);
  assert.equal((await handleVault(request(), config, async () => { throw new Error('private backend detail'); })).status, 503);
});
