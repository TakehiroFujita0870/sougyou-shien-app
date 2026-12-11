// Owner-only migration transport. No plaintext or credentials are written to stdout.
import { createCipheriv, createDecipheriv, createHash, randomBytes } from 'node:crypto';
import { readFileSync, writeFileSync, lstatSync, realpathSync } from 'node:fs';
import { resolve, dirname, basename } from 'node:path';
import { gzipSync, gunzipSync } from 'node:zlib';
import { pathToFileURL } from 'node:url';

export const digest = data => createHash('sha256').update(data).digest('hex');
export function transportParts(id, body) {
  if (body.length <= 5000000) return [{ id, body }];
  const parts = [];
  for (let offset = 0; offset < body.length; offset += 2000000)
    parts.push({ id: `${id}-part-${parts.length}`, body: body.subarray(offset, offset + 2000000) });
  return parts;
}
export function encrypt(data, key) {
  const nonce = randomBytes(12);
  const cipher = createCipheriv('aes-256-gcm', key, nonce);
  cipher.setAAD(Buffer.from('nebula-migration-v1'));
  const body = Buffer.concat([cipher.update(gzipSync(data)), cipher.final()]);
  return Buffer.concat([Buffer.from('NEBULA01'), nonce, cipher.getAuthTag(), body]);
}
export function decrypt(data, key) {
  if (data.subarray(0, 8).toString() !== 'NEBULA01') throw new Error('format');
  const cipher = createDecipheriv('aes-256-gcm', key, data.subarray(8, 20));
  cipher.setAAD(Buffer.from('nebula-migration-v1'));
  cipher.setAuthTag(data.subarray(20, 36));
  return gunzipSync(Buffer.concat([cipher.update(data.subarray(36)), cipher.final()]));
}
export function privateFile(path, data) {
  writeFileSync(path, data, { flag: 'wx', mode: 0o600 });
}
export function privateDirectory(path) {
  if (path !== realpathSync(path) || /(?:^|[\\/])OneDrive(?:[\\/]|$)/i.test(path)) throw new Error('unsafe directory');
  let cursor = path;
  while (true) {
    if (lstatSync(cursor).isSymbolicLink()) throw new Error('symlink');
    try { lstatSync(resolve(cursor, '.git')); throw new Error('repository'); }
    catch (error) { if (error.code !== 'ENOENT') throw error; }
    const parent = dirname(cursor);
    if (parent === cursor) break;
    cursor = parent;
  }
  const stat = lstatSync(path);
  if (!stat.isDirectory() || (process.platform !== 'win32' && (stat.mode & 0o077))) throw new Error('permissions');
}
export function prepare(directory, files) {
  directory = resolve(directory);
  privateDirectory(directory);
  const key = randomBytes(32);
  const token = randomBytes(32).toString('hex');
  const artifacts = [];
  if (!files.length || files.length > 10) throw new Error('file count');
  for (const [index, file] of files.entries()) {
    const data = readFileSync(file);
    const encrypted = encrypt(data, key);
    if (encrypted.length > 20000000) throw new Error('artifact capacity');
    if (!decrypt(encrypted, key).equals(data)) throw new Error('roundtrip');
    const id = `artifact-${index}`;
    privateFile(resolve(directory, `${id}.bin`), encrypted);
    artifacts.push({ id, bytes: encrypted.length, sha256: digest(encrypted),
      plaintext_sha256: digest(data), source_name: basename(file) });
  }
  privateFile(resolve(directory, 'recovery.key'), key);
  privateFile(resolve(directory, 'transfer.token'), token);
  privateFile(resolve(directory, 'manifest.json'), JSON.stringify({ version: 1, artifacts }));
  return { token_sha256: digest(token), artifacts: artifacts.map(({ id, bytes, sha256 }) => ({ id, bytes, sha256 })) };
}
export async function transfer(directory, endpoint) {
  directory = resolve(directory);
  privateDirectory(directory);
  const url = new URL(endpoint);
  if (url.protocol !== 'https:' || url.hostname !== 'ldzinyehwmkadkivzcqh.supabase.co' ||
      url.pathname !== '/functions/v1/nebula-migration-vault' || url.search || url.hash || url.username || url.password) throw new Error('destination');
  const manifest = JSON.parse(readFileSync(resolve(directory, 'manifest.json'), 'utf8'));
  const token = readFileSync(resolve(directory, 'transfer.token'), 'utf8');
  const key = readFileSync(resolve(directory, 'recovery.key'));
  for (const artifact of manifest.artifacts) {
    if (!/^artifact-[0-9]$/.test(artifact.id)) throw new Error('id');
    const body = readFileSync(resolve(directory, `${artifact.id}.bin`));
    if (body.length !== artifact.bytes || digest(body) !== artifact.sha256) throw new Error('local hash');
    const headers = { Authorization: `Bearer ${token}`, 'Content-Type': 'application/octet-stream' };
    const recoveredParts = [];
    for (const part of transportParts(artifact.id, body)) {
      const target = new URL(url); target.searchParams.set('id', part.id);
      const saved = await fetch(target, { method: 'POST', headers, body: part.body, redirect: 'error', signal: AbortSignal.timeout(60000) });
      if (!saved.ok) throw new Error(`upload HTTP ${saved.status}`);
      const downloaded = await fetch(target, { headers, redirect: 'error', signal: AbortSignal.timeout(60000) });
      if (!downloaded.ok) throw new Error(`download HTTP ${downloaded.status}`);
      const recoveredPart = Buffer.from(await downloaded.arrayBuffer());
      if (digest(recoveredPart) !== digest(part.body)) throw new Error('remote part hash');
      recoveredParts.push(recoveredPart);
    }
    const recovered = Buffer.concat(recoveredParts);
    if (digest(recovered) !== artifact.sha256 || digest(decrypt(recovered, key)) !== artifact.plaintext_sha256) throw new Error('remote hash');
  }
  return { verified_artifacts: manifest.artifacts.length };
}
if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  try {
    const [action, directory, ...args] = process.argv.slice(2);
    const result = action === 'prepare' ? prepare(directory, args) : action === 'transfer' ? await transfer(directory, args[0]) : null;
    if (!result) throw new Error('action');
    console.log(JSON.stringify(result));
  } catch (error) {
    const safeCode = /^(?:upload|download) HTTP [0-9]{3}$/.test(error.message) ? error.message : 'local_or_transport_validation';
    console.error(`Migration vault failed: ${safeCode}; no input details logged.`); process.exitCode = 1;
  }
}
