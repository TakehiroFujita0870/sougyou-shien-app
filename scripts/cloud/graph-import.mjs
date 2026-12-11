import { readFileSync } from 'node:fs';
import { randomBytes } from 'node:crypto';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { digest, privateDirectory, privateFile } from './migration-vault.mjs';

export const IMPORT_ENDPOINT = 'https://ldzinyehwmkadkivzcqh.supabase.co/functions/v1/nebula-graph-import';
export function makeRegistrySQL(config) {
  if (!Array.isArray(config.artifacts) || !config.artifacts.length) throw new Error('registry');
  const values = config.artifacts.map(c => {
    if (!/^(nodes|relationships|indexes|constraints)-[0-9]+$/.test(c.id) || c.kind !== c.id.split('-')[0] ||
        !/^[a-f0-9]{64}$/.test(c.sha256) || !Number.isInteger(c.bytes) || c.bytes < 1 || c.bytes > 500000 ||
        !Number.isInteger(c.records) || c.records < 1 || c.records > 2000) throw new Error('registry');
    return `('${c.id}','${c.kind}','${c.sha256}',${c.bytes},${c.records})`;
  });
  return `insert into nebula_graph.import_chunks(id,kind,content_hash,bytes,records) values ${values.join(',')};\n`;
}
export function splitRecords(body, byteLimit = 500000) {
  const chunks = []; let start = 0; let end = 0; let records = 0;
  for (let cursor = 0; cursor < body.length;) {
    const next = body.indexOf(10, cursor);
    if (next < 0 || next + 1 - cursor > byteLimit) throw new Error('record boundary');
    if (next + 1 - start > byteLimit || records >= 2000) {
      chunks.push({ body: body.subarray(start, end), records }); start = cursor; records = 0;
    }
    cursor = next + 1; end = cursor; records++;
  }
  if (records) chunks.push({ body: body.subarray(start, end), records });
  return chunks;
}
export function prepareGraphImport(source, output) {
  source = resolve(source); output = resolve(output);
  privateDirectory(source); privateDirectory(output);
  const manifest = JSON.parse(readFileSync(resolve(source, 'manifest.json'), 'utf8'));
  const token = randomBytes(32).toString('hex');
  const artifacts = [];
  for (const kind of ['nodes', 'relationships', 'indexes', 'constraints']) {
    const filename = `${kind}.jsonl`; const body = readFileSync(resolve(source, filename));
    if (digest(body) !== manifest.files[filename].sha256 || body.length !== manifest.files[filename].bytes) throw new Error('source hash');
    let count = 0;
    for (const [index, chunk] of splitRecords(body).entries()) {
      const id = `${kind}-${index}`;
      privateFile(resolve(output, `${id}.jsonl`), chunk.body);
      count += chunk.records;
      artifacts.push({ id, kind, bytes: chunk.body.length, records: chunk.records, sha256: digest(chunk.body) });
    }
    if (count !== manifest.files[filename].count) throw new Error('source count');
  }
  const config = { token_sha256: digest(token), expires_at: new Date(Date.now() + 7200000).toISOString(), artifacts };
  privateFile(resolve(output, 'transfer.token'), token);
  privateFile(resolve(output, 'config.json'), JSON.stringify(config));
  privateFile(resolve(output, 'registry.sql'), makeRegistrySQL(config));
  return config;
}
export async function transferGraphImport(directory) {
  directory = resolve(directory); privateDirectory(directory);
  const config = JSON.parse(readFileSync(resolve(directory, 'config.json'), 'utf8'));
  const token = readFileSync(resolve(directory, 'transfer.token'), 'utf8');
  let records = 0;
  for (const chunk of config.artifacts) {
    if (!/^(nodes|relationships|indexes|constraints)-[0-9]+$/.test(chunk.id)) throw new Error('chunk id');
    const body = readFileSync(resolve(directory, `${chunk.id}.jsonl`));
    if (body.length !== chunk.bytes || digest(body) !== chunk.sha256) throw new Error('local hash');
    const target = new URL(IMPORT_ENDPOINT); target.searchParams.set('id', chunk.id);
    const options = { headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/octet-stream' },
      redirect: 'error', signal: AbortSignal.timeout(60000) };
    const saved = await fetch(target, { ...options, method: 'POST', body });
    if (!saved.ok) throw new Error(`upload HTTP ${saved.status}`);
    const response = await fetch(target, options);
    if (!response.ok) throw new Error(`download HTTP ${response.status}`);
    const recovered = Buffer.from(await response.arrayBuffer());
    if (digest(recovered) !== chunk.sha256 || recovered.length !== chunk.bytes) throw new Error('remote hash');
    records += chunk.records;
  }
  return { verified_chunks: config.artifacts.length, verified_records: records };
}
if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  try {
    const [action, ...args] = process.argv.slice(2);
    const result = action === 'prepare' ? prepareGraphImport(...args) : action === 'transfer' ? await transferGraphImport(args[0]) : null;
    if (!result) throw new Error('action');
    console.log(JSON.stringify(result));
  } catch (error) {
    const code = /^(upload|download) HTTP [0-9]{3}$/.test(error.message) ? error.message : 'validation_or_transport';
    console.error(`Graph import failed: ${code}; no record details logged.`); process.exitCode = 1;
  }
}
