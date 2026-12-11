import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, writeFileSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { digest } from './migration-vault.mjs';
import { splitRecords, prepareGraphImport, makeRegistrySQL } from './graph-import.mjs';

test('splits only at LF, preserving UTF8 and every byte, and rejects oversized/incomplete records', () => {
  const body = Buffer.from('架空一\n架空二\n架空三\n');
  const chunks = splitRecords(body, 11);
  assert.equal(chunks.length, 3);
  assert.equal(chunks.reduce((n, c) => n + c.records, 0), 3);
  assert.deepEqual(Buffer.concat(chunks.map(c => c.body)), body);
  assert.throws(() => splitRecords(Buffer.from('no-newline')));
  assert.throws(() => splitRecords(Buffer.from('large-line\n'), 4));
});
test('prepare pins all files and refuses changed source or overwrite; token is not returned', () => {
  const source = mkdtempSync(join(tmpdir(), 'nebula-source-'));
  const out = mkdtempSync(join(tmpdir(), 'nebula-intake-'));
  const files = {};
  for (const kind of ['nodes', 'relationships', 'indexes', 'constraints']) {
    const body = Buffer.from('{"synthetic":true}\n');
    files[`${kind}.jsonl`] = { sha256: digest(body), bytes: body.length, count: 1 };
    writeFileSync(join(source, `${kind}.jsonl`), body);
  }
  writeFileSync(join(source, 'manifest.json'), JSON.stringify({ files }));
  const config = prepareGraphImport(source, out);
  assert.equal(config.artifacts.length, 4);
  assert.equal(readFileSync(join(out, 'registry.sql'), 'utf8'), makeRegistrySQL(config));
  assert.throws(() => makeRegistrySQL({ artifacts: [{ ...config.artifacts[0], id: "nodes-0');drop table x;--" }] }));
  assert.ok(!JSON.stringify(config).includes(readFileSync(join(out, 'transfer.token'), 'utf8')));
  assert.throws(() => prepareGraphImport(source, out));
  writeFileSync(join(source, 'nodes.jsonl'), 'changed\n');
  assert.throws(() => prepareGraphImport(source, mkdtempSync(join(tmpdir(), 'nebula-intake-'))));
});
