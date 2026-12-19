import { Buffer } from "node:buffer";
import { createHash } from "node:crypto";
import { TableProof, V2_FORMAT } from "./export-format.mjs";

export const OWNER_ID = "owner-mvp";
export const BACKUP_FORMAT = "nebula-backup-v1";
export const MAX_EXPORT_BYTES = 32 * 1024 * 1024;
export const MAX_LINE_BYTES = 256 * 1024;
export const MAX_RECORDS = 100_000;
export const CHUNK_BYTES = 1024 * 1024;
export const STATE_KEY = "nebula-backup/v1/state";
export const GENERATION_PREFIX = "nebula-backup/v1/g/";
export const BACKUP_TABLES = Object.freeze([
  "nodes",
  "relationships",
  "runtime_nodes",
  "runtime_relationships",
  "aggregate_snapshots",
  "runtime_receipts",
  "import_chunks",
  "schema_definitions",
]);

const TABLE_SET = new Set(BACKUP_TABLES);
const GENERATION_RE = /^([a-z0-9]{1,12})-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i;
const MAX_ORPHAN_DELETES = 800;
const ORPHAN_MIN_AGE_MS = 24 * 60 * 60 * 1000;
const textEncoder = new TextEncoder();

export class BackupFailure extends Error {
  constructor(code, status = 503) {
    super(code);
    this.code = code;
    this.status = status;
  }
}

function fail(code, status) {
  throw new BackupFailure(code, status);
}

function arrayBufferOf(bytes) {
  return bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength);
}

function generationTime(generation) {
  const match = GENERATION_RE.exec(generation);
  if (!match) return null;
  const timestamp = Number.parseInt(match[1], 36);
  return Number.isSafeInteger(timestamp) ? timestamp : null;
}

function validatePointer(raw) {
  if (raw === null) return { format: BACKUP_FORMAT, generations: [] };
  let state;
  try {
    state = JSON.parse(raw);
  } catch {
    fail("backup_state_unavailable", 503);
  }
  if (!state || state.format !== BACKUP_FORMAT || !Array.isArray(state.generations) || state.generations.length > 7) {
    fail("backup_state_unavailable", 503);
  }
  const seen = new Set();
  for (const item of state.generations) {
    if (!item || typeof item !== "object" || generationTime(item.generation) === null
      || typeof item.committed_at !== "string" || !Number.isFinite(Date.parse(item.committed_at))
      || !Number.isSafeInteger(item.chunk_count) || item.chunk_count < 1 || item.chunk_count > 32
      || !/^[A-Za-z0-9_-]{16}$/.test(item.manifest_iv)
      || !/^[A-Za-z0-9_-]{300,11000}$/.test(item.wrapped_key)
      || !/^[a-f0-9]{64}$/.test(item.manifest_sha256)
      || !Number.isSafeInteger(item.manifest_cipher_bytes) || item.manifest_cipher_bytes < 16
      || seen.has(item.generation)) {
      fail("backup_state_unavailable", 503);
    }
    seen.add(item.generation);
  }
  return state;
}

function importablePublicJwk(configValue) {
  if (typeof configValue !== "string" || configValue.length > 12_000) fail("backup_config_unavailable", 503);
  let jwk;
  try {
    jwk = JSON.parse(configValue);
  } catch {
    fail("backup_config_unavailable", 503);
  }
  const privateFields = ["d", "p", "q", "dp", "dq", "qi", "oth"];
  if (!jwk || jwk.kty !== "RSA" || typeof jwk.n !== "string" || typeof jwk.e !== "string"
    || jwk.alg !== "RSA-OAEP-256" || jwk.ext !== true || !Array.isArray(jwk.key_ops)
    || jwk.key_ops.length !== 1 || jwk.key_ops[0] !== "encrypt"
    || privateFields.some((field) => Object.hasOwn(jwk, field))) {
    fail("backup_config_unavailable", 503);
  }
  return { kty: "RSA", n: jwk.n, e: jwk.e, alg: jwk.alg, key_ops: ["encrypt"], ext: true };
}

function safeFrame(line) {
  try {
    const frame = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(line));
    if (!frame || typeof frame !== "object" || Array.isArray(frame)) fail("invalid_export", 502);
    return frame;
  } catch (error) {
    if (error instanceof BackupFailure) throw error;
    fail("invalid_export", 502);
  }
}

function equalCounts(actual, expected) {
  if (!expected || typeof expected !== "object" || Array.isArray(expected)) return false;
  for (const [table, count] of Object.entries(expected)) {
    if (!TABLE_SET.has(table) || !Number.isSafeInteger(count) || count < 0 || count !== (actual[table] ?? 0)) return false;
  }
  for (const [table, count] of Object.entries(actual)) {
    if (expected[table] !== count) return false;
  }
  return true;
}

function newIv(cryptoImpl, usedIvs) {
  for (let attempt = 0; attempt < 8; attempt += 1) {
    const bytes = cryptoImpl.getRandomValues(new Uint8Array(12));
    const encoded = Buffer.from(bytes).toString("base64url");
    if (!usedIvs.has(encoded)) {
      usedIvs.add(encoded);
      return { bytes, encoded };
    }
  }
  fail("backup_crypto_unavailable", 503);
}

async function putBytes(kv, key, bytes, stagedKeys) {
  stagedKeys.push(key);
  await kv.put(key, arrayBufferOf(bytes));
}

async function removeStaged(kv, stagedKeys) {
  for (const key of stagedKeys) {
    try { await kv.delete(key); } catch { /* Preserve the previous pointer; an orphan sweep retries later. */ }
  }
}

async function sweepOrphans(kv, activeGenerations, now) {
  try {
    const listed = await kv.list({ prefix: GENERATION_PREFIX, limit: 1000 });
    const removable = [];
    for (const item of listed.keys ?? []) {
      const suffix = item.name.slice(GENERATION_PREFIX.length);
      const slash = suffix.indexOf("/");
      const generation = slash < 0 ? "" : suffix.slice(0, slash);
      const createdAt = generationTime(generation);
      if (createdAt !== null && !activeGenerations.has(generation) && now - createdAt >= ORPHAN_MIN_AGE_MS) {
        removable.push(item.name);
        if (removable.length === MAX_ORPHAN_DELETES) break;
      }
    }
    for (const key of removable) {
      try { await kv.delete(key); } catch { /* Cleanup is retried on a later run. */ }
    }
  } catch {
    // Retention is represented by the committed pointer; cleanup can be retried later.
  }
}

function generationId(cryptoImpl, now) {
  return `${now.toString(36)}-${cryptoImpl.randomUUID()}`;
}

async function getExportResponse(env) {
  if (!env.DOMAIN_API || typeof env.DOMAIN_API.fetch !== "function") fail("backup_unavailable", 503);
  let response;
  try {
    response = await env.DOMAIN_API.fetch(new Request("https://domain-api.internal/backup/export", {
      method: "POST",
      headers: {
        accept: "application/x-ndjson",
        "content-type": "application/json",
        "x-local-owner-id": OWNER_ID,
      },
      body: "{}",
    }));
  } catch {
    fail("backup_unavailable", 503);
  }
  if (response.status !== 200 || response.headers.get("content-type")?.split(";", 1)[0].trim().toLowerCase() !== "application/x-ndjson"
    || !response.body) {
    try { await response.body?.cancel(); } catch { /* No response body is exposed. */ }
    fail("backup_unavailable", 503);
  }
  return response.body;
}

export async function runBackup(env, { cryptoImpl = globalThis.crypto, now = Date.now } = {}) {
  const kv = env.BACKUP_KV;
  if (!kv || typeof kv.get !== "function" || typeof kv.put !== "function" || typeof kv.delete !== "function"
    || typeof kv.list !== "function") fail("backup_unavailable", 503);

  let pointerAttempted = false;
  const stagedKeys = [];
  let reader;
  try {
    const previous = validatePointer(await kv.get(STATE_KEY));
    const startedAt = now();
    const today = new Date(startedAt).toISOString().slice(0, 10);
    if (previous.generations.some((item) => item.committed_at.slice(0, 10) === today)) {
      fail("already_backed_up", 409);
    }

    const jwk = importablePublicJwk(env.BACKUP_RECIPIENT_PUBLIC_JWK);
    const rsaKey = await cryptoImpl.subtle.importKey("jwk", jwk, { name: "RSA-OAEP", hash: "SHA-256" }, false, ["encrypt"]);
    if (rsaKey.algorithm.name !== "RSA-OAEP" || rsaKey.algorithm.modulusLength < 2048 || rsaKey.algorithm.modulusLength > 8192) {
      fail("backup_config_unavailable", 503);
    }
    const aesKey = await cryptoImpl.subtle.generateKey({ name: "AES-GCM", length: 256 }, true, ["encrypt"]);
    const generation = generationId(cryptoImpl, startedAt);
    const generationPrefix = `${GENERATION_PREFIX}${generation}/`;
    const usedIvs = new Set();
    const recordDigest = createHash("sha256");
    const tableCounts = Object.create(null);
    const chunkBuffer = Buffer.allocUnsafe(CHUNK_BYTES);
    let chunkUsed = 0;
    let chunkDigest = createHash("sha256");
    let chunkIndex = 0;
    let frameCount = 0;
    let recordCount = 0;
    let totalBytes = 0;
    let carry = Buffer.alloc(0);
    let stage = 0;
    let tableProof;
    let trailer;
    const chunks = [];

    async function flushChunk() {
      if (chunkUsed === 0) return;
      if (chunkIndex >= 32) fail("invalid_export", 502);
      const iv = newIv(cryptoImpl, usedIvs);
      const key = `${generationPrefix}chunk/${String(chunkIndex).padStart(2, "0")}`;
      const aad = textEncoder.encode(`${BACKUP_FORMAT}|${generation}|chunk|${chunkIndex}`);
      const encrypted = Buffer.from(await cryptoImpl.subtle.encrypt(
        { name: "AES-GCM", iv: iv.bytes, additionalData: aad, tagLength: 128 }, aesKey, chunkBuffer.subarray(0, chunkUsed),
      ));
      const plainBytes = chunkUsed;
      const plainSha256 = chunkDigest.digest("hex");
      const cipherSha256 = createHash("sha256").update(encrypted).digest("hex");
      await putBytes(kv, key, encrypted, stagedKeys);
      chunks.push({
        index: chunkIndex,
        key,
        iv: iv.encoded,
        plain_bytes: plainBytes,
        cipher_bytes: encrypted.byteLength,
        plain_sha256: plainSha256,
        cipher_sha256: cipherSha256,
      });
      chunkIndex += 1;
      chunkBuffer.fill(0, 0, chunkUsed);
      chunkUsed = 0;
      chunkDigest = createHash("sha256");
    }

    async function appendBytes(bytes) {
      let offset = 0;
      while (offset < bytes.byteLength) {
        if (chunkUsed === CHUNK_BYTES) await flushChunk();
        const count = Math.min(CHUNK_BYTES - chunkUsed, bytes.byteLength - offset);
        const part = bytes.subarray(offset, offset + count);
        part.copy(chunkBuffer, chunkUsed);
        chunkDigest.update(part);
        chunkUsed += count;
        offset += count;
      }
    }

    async function acceptLine(line) {
      if (line.byteLength === 0 || line.byteLength > MAX_LINE_BYTES || line.at(-1) === 0x0d || trailer) {
        fail("invalid_export", 502);
      }
      if (++frameCount > MAX_RECORDS) fail("invalid_export", 502);
      const frame = safeFrame(line);
      if (stage === 0) {
        if (frame.type !== "header" || ![BACKUP_FORMAT, V2_FORMAT].includes(frame.format) || frame.owner_id !== OWNER_ID) fail("invalid_export", 502);
        if (frame.format === V2_FORMAT) {
          tableProof = new TableProof();
          Object.assign(tableCounts, tableProof.counts);
        }
        stage = 1;
      } else if (frame.type === "record") {
        if (!(tableProof ? tableProof.add(frame.table, line) : TABLE_SET.has(frame.table)) || !frame.record || typeof frame.record !== "object" || Array.isArray(frame.record)
          || ++recordCount > MAX_RECORDS) fail("invalid_export", 502);
        recordDigest.update(line);
        recordDigest.update("\n");
        tableCounts[frame.table] = (tableCounts[frame.table] ?? 0) + 1;
      } else if (frame.type === "trailer") {
        if (!Number.isSafeInteger(frame.record_count) || frame.record_count !== recordCount
          || typeof frame.records_sha256 !== "string" || !/^[a-f0-9]{64}$/.test(frame.records_sha256)
          || !(tableProof ? tableProof.matches(frame.table_counts, frame.table_sha256) : equalCounts(tableCounts, frame.table_counts))
          || recordDigest.digest("hex") !== frame.records_sha256) {
          fail("invalid_export", 502);
        }
        trailer = frame;
      } else {
        fail("invalid_export", 502);
      }
      await appendBytes(line);
      await appendBytes(Buffer.from("\n"));
    }

    reader = (await getExportResponse(env)).getReader();
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!(value instanceof Uint8Array)) fail("invalid_export", 502);
      totalBytes += value.byteLength;
      if (totalBytes > MAX_EXPORT_BYTES) fail("invalid_export", 502);
      const incoming = Buffer.from(value.buffer, value.byteOffset, value.byteLength);
      let offset = 0;
      while (offset < incoming.byteLength) {
        const newline = incoming.indexOf(0x0a, offset);
        if (newline < 0) {
          const part = incoming.subarray(offset);
          if (carry.byteLength + part.byteLength > MAX_LINE_BYTES) fail("invalid_export", 502);
          carry = carry.byteLength ? Buffer.concat([carry, part]) : Buffer.from(part);
          break;
        }
        const part = incoming.subarray(offset, newline);
        const line = carry.byteLength ? Buffer.concat([carry, part]) : part;
        if (line.byteLength > MAX_LINE_BYTES) fail("invalid_export", 502);
        carry = Buffer.alloc(0);
        await acceptLine(line);
        offset = newline + 1;
      }
    }
    if (carry.byteLength !== 0 || stage !== 1 || !trailer) fail("invalid_export", 502);
    await flushChunk();

    const rawAesKey = await cryptoImpl.subtle.exportKey("raw", aesKey);
    const wrappedKey = Buffer.from(await cryptoImpl.subtle.encrypt({ name: "RSA-OAEP" }, rsaKey, rawAesKey)).toString("base64url");
    const manifest = {
      format: BACKUP_FORMAT,
      owner_id: OWNER_ID,
      generation,
      created_at: new Date(startedAt).toISOString(),
      record_count: recordCount,
      table_counts: tableCounts,
      records_sha256: trailer.records_sha256,
      plain_bytes: totalBytes,
      chunk_count: chunks.length,
      chunks,
    };
    const manifestBytes = Buffer.from(JSON.stringify(manifest), "utf8");
    const manifestIv = newIv(cryptoImpl, usedIvs);
    const manifestKey = `${generationPrefix}manifest`;
    const encryptedManifest = Buffer.from(await cryptoImpl.subtle.encrypt(
      { name: "AES-GCM", iv: manifestIv.bytes, additionalData: textEncoder.encode(`${BACKUP_FORMAT}|${generation}|manifest`), tagLength: 128 },
      aesKey,
      manifestBytes,
    ));
    await putBytes(kv, manifestKey, encryptedManifest, stagedKeys);

    const committedAt = new Date(now()).toISOString();
    const entry = {
      generation,
      committed_at: committedAt,
      chunk_count: chunks.length,
      manifest_iv: manifestIv.encoded,
      wrapped_key: wrappedKey,
      manifest_sha256: createHash("sha256").update(encryptedManifest).digest("hex"),
      manifest_cipher_bytes: encryptedManifest.byteLength,
    };
    const previousDaily = previous.generations.filter((item) => item.committed_at.slice(0, 10) !== committedAt.slice(0, 10));
    const generations = [entry, ...previousDaily]
      .sort((left, right) => Date.parse(right.committed_at) - Date.parse(left.committed_at))
      .slice(0, 7);
    const nextState = { format: BACKUP_FORMAT, generations };

    // KV is eventually consistent and has no compare-and-swap. The pointer is written only after
    // every encrypted object is stored; if this call has an ambiguous failure, keep the staged
    // generation because the pointer may already reference it.
    pointerAttempted = true;
    await kv.put(STATE_KEY, JSON.stringify(nextState));
    await sweepOrphans(kv, new Set(generations.map((item) => item.generation)), now());
    return {
      generation,
      committed_at: committedAt,
      record_count: recordCount,
      chunk_count: chunks.length,
      records_sha256: trailer.records_sha256,
    };
  } catch (error) {
    if (!pointerAttempted) await removeStaged(kv, stagedKeys);
    if (error instanceof BackupFailure) throw error;
    throw new BackupFailure("backup_unavailable", 503);
  } finally {
    try { await reader?.cancel(); } catch { /* The source may already be closed. */ }
    try { reader?.releaseLock(); } catch { /* The reader may not have been acquired. */ }
  }
}
