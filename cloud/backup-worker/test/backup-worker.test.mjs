import test from "node:test";
import assert from "node:assert/strict";
import { Buffer } from "node:buffer";
import {
  createDecipheriv,
  createHash,
  generateKeyPairSync,
  privateDecrypt,
  randomUUID,
  webcrypto,
} from "node:crypto";
import { mkdir, mkdtemp, readFile, readdir, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import worker from "../src/index.mjs";
import { verifyBackupDirectory } from "../scripts/verify-backup.mjs";
import {
  BACKUP_FORMAT,
  GENERATION_PREFIX,
  OWNER_ID,
  STATE_KEY,
  runBackup,
} from "../src/backup.mjs";

function exportBody(records, { digestOverride } = {}) {
  const lines = [JSON.stringify({ type: "header", format: BACKUP_FORMAT, owner_id: OWNER_ID, snapshot_started_at: "synthetic" })];
  const counts = Object.create(null);
  for (const { table, record } of records) {
    lines.push(JSON.stringify({ type: "record", table, record }));
    counts[table] = (counts[table] ?? 0) + 1;
  }
  const digest = createHash("sha256");
  for (const line of lines.slice(1)) digest.update(`${line}\n`);
  lines.push(JSON.stringify({
    type: "trailer",
    record_count: records.length,
    table_counts: counts,
    records_sha256: digestOverride ?? digest.digest("hex"),
  }));
  return Buffer.from(`${lines.join("\n")}\n`, "utf8");
}

test("v2 exports and v1 generations can be verified together", async () => {
  const { V2_TABLES } = await import("../src/export-format.mjs");
  const records = [
    { table: "claims", record: { id: "synthetic-1" } },
    { table: "ideas", record: { id: "synthetic-2" } },
    { table: "claims", record: { id: "synthetic-3" } },
  ];
  const rows = records.map((row) => JSON.stringify({ type: "record", ...row }));
  const hash = (s) => createHash("sha256").update(s).digest("hex");
  const counts = Object.fromEntries(V2_TABLES.map((table) => [table, records.filter((r) => r.table === table).length]));
  const hashes = Object.fromEntries(V2_TABLES.map((table) => [table,
    hash(rows.filter((_, i) => records[i].table === table).map((line) => `${line}\n`).join(""))]));
  const trailer = { type: "trailer", record_count: rows.length, table_counts: counts,
    table_sha256: hashes, records_sha256: hash(rows.map((line) => `${line}\n`).join("")) };
  const body = (t) => Buffer.from([JSON.stringify({ type: "header", format: "nebula-backup-v2", owner_id: OWNER_ID }),
    ...rows, JSON.stringify(t), ""].join("\n"));
  const kv = new MemoryKV();
  const { env, recipient } = makeEnv(kv, exportBody([{ table: "nodes", record: { id: "old" } }]));
  const now = Date.parse("2026-12-12T03:00:00.000Z");
  await runBackup(env, { cryptoImpl: webcrypto, now: () => now });
  const v2Env = { ...env, DOMAIN_API: { async fetch() {
    return new Response(chunkedBody(body(trailer)), { headers: { "content-type": "application/x-ndjson" } });
  } } };
  await runBackup(v2Env, { cryptoImpl: webcrypto, now: () => now + 86400000 });
  const { state } = verifyStoredGeneration(kv, recipient.privateKey);
  assert.equal(state.generations.length, 2);
  const root = await mkdtemp(join(tmpdir(), "nebula-v2-test-"));
  try {
    const privateKeyPath = join(root, "private.json");
    await writeFile(privateKeyPath, JSON.stringify(recipient.privateKey.export({ format: "jwk" })), { mode: 0o600 });
    for (const [index, entry] of state.generations.entries()) {
      const directory = join(root, `bundle-${index}`);
      await mkdir(directory, { mode: 0o700 });
      await writeFile(join(directory, "pointer.json"), JSON.stringify(state));
      const prefix = `${GENERATION_PREFIX}${entry.generation}/`;
      await writeFile(join(directory, "manifest.bin"), bytesFromKv(kv, `${prefix}manifest`));
      for (let i = 0; i < entry.chunk_count; i++) {
        const name = `chunk-${String(i).padStart(2, "0")}`;
        await writeFile(join(directory, `${name}.bin`), bytesFromKv(kv, `${prefix}chunk/${String(i).padStart(2, "0")}`));
      }
      const outputPath = join(root, `restored-${index}.ndjson`);
      await verifyBackupDirectory({ directory, privateKeyPath, outputPath, generation: entry.generation });
      assert.deepEqual(await readFile(outputPath), index === 0 ? body(trailer) : exportBody([{ table: "nodes", record: { id: "old" } }]));
    }
  } finally {
    await rm(root, { recursive: true, force: true });
  }
  for (const bad of [ { ...trailer, table_sha256: { ...hashes, claims: "0".repeat(64) } },
    { ...trailer, table_counts: { ...counts, ideas: 0 } },
    { ...trailer, table_sha256: {} } ]) {
    await assert.rejects(runBackup({ ...v2Env, DOMAIN_API: { async fetch() {
      return new Response(chunkedBody(body(bad)), { headers: { "content-type": "application/x-ndjson" } });
    } } }, { cryptoImpl: webcrypto, now: () => now + 2 * 86400000 }), (e) => e.code === "invalid_export");
  }
});

function chunkedBody(bytes, chunkSize = 113) {
  return new ReadableStream({
    start(controller) {
      for (let offset = 0; offset < bytes.byteLength; offset += chunkSize) {
        controller.enqueue(new Uint8Array(bytes.subarray(offset, Math.min(bytes.byteLength, offset + chunkSize))));
      }
      controller.close();
    },
  });
}

class MemoryKV {
  values = new Map();
  operations = [];
  failStatePut = false;
  failStatePutAfterWrite = false;

  async get(key) {
    const value = this.values.get(key);
    return value === undefined ? null : typeof value === "string" ? value : Buffer.from(value);
  }

  async put(key, value) {
    this.operations.push(["put", key]);
    if (key === STATE_KEY && this.failStatePut) throw new Error("synthetic private failure");
    this.values.set(key, typeof value === "string" ? value : Buffer.from(value));
    if (key === STATE_KEY && this.failStatePutAfterWrite) throw new Error("synthetic ambiguous pointer failure");
  }

  async delete(key) {
    this.operations.push(["delete", key]);
    this.values.delete(key);
  }

  async list({ prefix }) {
    return {
      keys: [...this.values.keys()].filter((key) => key.startsWith(prefix)).map((name) => ({ name })),
      list_complete: true,
      cursor: "",
    };
  }
}

function recipientKeys() {
  const pair = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const publicJwk = {
    ...pair.publicKey.export({ format: "jwk" }),
    alg: "RSA-OAEP-256",
    key_ops: ["encrypt"],
    ext: true,
  };
  return { publicJwk: JSON.stringify(publicJwk), privateKey: pair.privateKey };
}

function makeEnv(kv, bytes, { status = 200, contentType = "application/x-ndjson" } = {}) {
  const recipient = recipientKeys();
  const calls = [];
  const env = {
    BACKUP_KV: kv,
    BACKUP_RECIPIENT_PUBLIC_JWK: recipient.publicJwk,
    DOMAIN_API: {
      async fetch(request) {
        calls.push(request);
        return new Response(status === 200 ? chunkedBody(bytes) : "synthetic backend detail", {
          status,
          headers: { "content-type": contentType },
        });
      },
    },
  };
  return { env, recipient, calls };
}

function bytesFromKv(kv, key) {
  const value = kv.values.get(key);
  assert.ok(value, `missing synthetic KV object ${key}`);
  return Buffer.from(value);
}

function decryptGcm(ciphertext, key, ivText, aad) {
  const decipher = createDecipheriv("aes-256-gcm", key, Buffer.from(ivText, "base64url"));
  decipher.setAAD(Buffer.from(aad));
  decipher.setAuthTag(ciphertext.subarray(ciphertext.byteLength - 16));
  return Buffer.concat([decipher.update(ciphertext.subarray(0, -16)), decipher.final()]);
}

function verifyStoredGeneration(kv, privateKey) {
  const state = JSON.parse(kv.values.get(STATE_KEY));
  const entry = state.generations[0];
  const generation = entry.generation;
  const aesKey = privateDecrypt({ key: privateKey, oaepHash: "sha256" }, Buffer.from(entry.wrapped_key, "base64url"));
  const manifestCiphertext = bytesFromKv(kv, `${GENERATION_PREFIX}${generation}/manifest`);
  assert.equal(createHash("sha256").update(manifestCiphertext).digest("hex"), entry.manifest_sha256);
  const manifest = JSON.parse(decryptGcm(
    manifestCiphertext,
    aesKey,
    entry.manifest_iv,
    `${BACKUP_FORMAT}|${generation}|manifest`,
  ).toString("utf8"));
  const plaintext = [];
  const usedIvs = new Set([entry.manifest_iv]);
  for (const chunk of manifest.chunks) {
    assert.equal(chunk.index, plaintext.length);
    assert.ok(!usedIvs.has(chunk.iv), "IVs are unique within a generation");
    usedIvs.add(chunk.iv);
    const ciphertext = bytesFromKv(kv, chunk.key);
    assert.equal(ciphertext.byteLength, chunk.cipher_bytes);
    assert.equal(createHash("sha256").update(ciphertext).digest("hex"), chunk.cipher_sha256);
    const clear = decryptGcm(ciphertext, aesKey, chunk.iv, `${BACKUP_FORMAT}|${generation}|chunk|${chunk.index}`);
    assert.equal(clear.byteLength, chunk.plain_bytes);
    assert.equal(createHash("sha256").update(clear).digest("hex"), chunk.plain_sha256);
    plaintext.push(clear);
  }
  const full = Buffer.concat(plaintext);
  assert.equal(full.byteLength, manifest.plain_bytes);
  const records = full.toString("utf8").split("\n").slice(1, -2);
  const digest = createHash("sha256");
  for (const line of records) digest.update(`${line}\n`);
  assert.equal(digest.digest("hex"), manifest.records_sha256);
  return { full, manifest, state };
}

test("writes encrypted chunks and manifest before the seven-generation pointer, then decrypts cleanly", async () => {
  const bytes = exportBody([
    { table: "nodes", record: { element_id: "synthetic-node-1", name: "sample" } },
    { table: "runtime_relationships", record: { id: "synthetic-rel-1", type: "related_to" } },
  ]);
  const kv = new MemoryKV();
  const { env, recipient, calls } = makeEnv(kv, bytes);
  const result = await runBackup(env, { cryptoImpl: webcrypto, now: () => Date.parse("2026-12-12T03:00:00.000Z") });

  assert.equal(result.record_count, 2);
  assert.equal(calls.length, 1);
  assert.equal(new URL(calls[0].url).pathname, "/backup/export");
  assert.equal(calls[0].headers.get("x-local-owner-id"), OWNER_ID);
  assert.equal(await calls[0].text(), "{}");
  const puts = kv.operations.filter(([operation]) => operation === "put").map(([, key]) => key);
  assert.equal(puts.at(-1), STATE_KEY);
  assert.equal(puts.filter((key) => key.endsWith("/manifest")).length, 1);
  const restored = verifyStoredGeneration(kv, recipient.privateKey);
  assert.deepEqual(restored.full, bytes);
  assert.equal(restored.state.generations.length, 1);
  assert.equal(restored.manifest.record_count, 2);
});

test("local verifier decrypts a synthetic full backup and writes a private output file", async () => {
  const bytes = exportBody(Array.from({ length: 5 }, (_, index) => ({
    table: index === 4 ? "runtime_receipts" : "nodes",
    record: { id: `synthetic-${index}`, value: "test-only", padding: "x".repeat(240_000) },
  })));
  const kv = new MemoryKV();
  const { env, recipient } = makeEnv(kv, bytes);
  await runBackup(env, { cryptoImpl: webcrypto, now: () => Date.parse("2026-12-12T03:00:00.000Z") });

  const root = await mkdtemp(join(tmpdir(), "nebula-backup-test-"));
  try {
    const bundle = join(root, "bundle");
    await mkdir(bundle, { mode: 0o700 });
    const state = JSON.parse(kv.values.get(STATE_KEY));
    const entry = state.generations[0];
    await writeFile(join(bundle, "pointer.json"), JSON.stringify(state), { mode: 0o600 });
    await writeFile(join(bundle, "manifest.bin"), bytesFromKv(kv, `${GENERATION_PREFIX}${entry.generation}/manifest`), { mode: 0o600 });
    const manifest = verifyStoredGeneration(kv, recipient.privateKey).manifest;
    for (const chunk of manifest.chunks) {
      await writeFile(join(bundle, `chunk-${String(chunk.index).padStart(2, "0")}.bin`), bytesFromKv(kv, chunk.key), { mode: 0o600 });
    }
    const privateKeyPath = join(root, "owner-private-key.json");
    await writeFile(privateKeyPath, JSON.stringify(recipient.privateKey.export({ format: "jwk" })), { mode: 0o600 });
    const outputPath = join(root, "restored.ndjson");
    const result = await verifyBackupDirectory({ directory: bundle, privateKeyPath, outputPath });
    assert.equal(result.record_count, 5);
    assert.equal(manifest.chunk_count, 2, "the verifier round-trips across a one MiB encryption boundary");
    assert.equal(result.records_sha256, manifest.records_sha256);
    assert.deepEqual(await readFile(outputPath), bytes);
    assert.equal((await stat(outputPath)).mode & 0o777, 0o600);
    await assert.rejects(
      verifyBackupDirectory({ directory: bundle, privateKeyPath, outputPath }),
      (error) => error.message === "backup_verification_failed",
    );
    assert.deepEqual(await readFile(outputPath), bytes, "an existing destination is preserved");
    assert.equal((await readdir(root)).some(name => name.includes(".partial-")), false);

    await writeFile(join(bundle, "chunk-00.bin"), Buffer.from("tampered"), { mode: 0o600 });
    const rejectedOutput = join(root, "rejected.ndjson");
    await assert.rejects(
      verifyBackupDirectory({ directory: bundle, privateKeyPath, outputPath: rejectedOutput }),
      (error) => error.message === "backup_verification_failed",
    );
    await assert.rejects(readFile(rejectedOutput), { code: "ENOENT" });
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test("rejects a second visible successful run on the same UTC day before calling the export service", async () => {
  const kv = new MemoryKV();
  const now = Date.parse("2026-12-12T03:00:00.000Z");
  kv.values.set(STATE_KEY, JSON.stringify({
    format: BACKUP_FORMAT,
    generations: [{
      generation: `${now.toString(36)}-${randomUUID()}`,
      committed_at: new Date(now).toISOString(),
      chunk_count: 1,
      manifest_iv: "AAAAAAAAAAAAAAAA",
      wrapped_key: Buffer.alloc(256, 4).toString("base64url"),
      manifest_sha256: "a".repeat(64),
      manifest_cipher_bytes: 16,
    }],
  }));
  const { env, calls } = makeEnv(kv, exportBody([]));
  await assert.rejects(runBackup(env, { cryptoImpl: webcrypto, now: () => now }), (error) => error.code === "already_backed_up");
  assert.equal(calls.length, 0);
  assert.equal(kv.operations.length, 0);
});

test("keeps the prior complete generation if the final pointer write fails", async () => {
  const kv = new MemoryKV();
  const previousTime = Date.parse("2026-12-11T03:00:00.000Z");
  const oldGeneration = `${previousTime.toString(36)}-${randomUUID()}`;
  const oldEntry = {
    generation: oldGeneration,
    committed_at: new Date(previousTime).toISOString(),
    chunk_count: 1,
    manifest_iv: "AAAAAAAAAAAAAAAA",
    wrapped_key: Buffer.alloc(256, 5).toString("base64url"),
    manifest_sha256: "b".repeat(64),
    manifest_cipher_bytes: 16,
  };
  const priorState = { format: BACKUP_FORMAT, generations: [oldEntry] };
  kv.values.set(STATE_KEY, JSON.stringify(priorState));
  kv.values.set(`${GENERATION_PREFIX}${oldGeneration}/manifest`, Buffer.from("old-complete-generation"));
  kv.failStatePut = true;
  const { env } = makeEnv(kv, exportBody([{ table: "nodes", record: { id: "new" } }]));
  await assert.rejects(
    runBackup(env, { cryptoImpl: webcrypto, now: () => Date.parse("2026-12-12T03:00:00.000Z") }),
    (error) => error.code === "backup_unavailable",
  );
  assert.deepEqual(JSON.parse(kv.values.get(STATE_KEY)), priorState);
  assert.ok(kv.values.has(`${GENERATION_PREFIX}${oldGeneration}/manifest`));
  const stagedNewKeys = [...kv.values.keys()].filter((key) => key.startsWith(GENERATION_PREFIX) && !key.includes(oldGeneration));
  assert.equal(stagedNewKeys.length, 2, "ambiguous pointer failures keep the complete staged generation for safe retry");
  assert.ok(stagedNewKeys.some((key) => key.endsWith("/manifest")));
});

test("aborts a bad trailer hash and removes uncommitted encrypted chunks", async () => {
  const rows = Array.from({ length: 5 }, (_, index) => ({
    table: "nodes",
    record: { id: `synthetic-${index}`, padding: "x".repeat(240_000) },
  }));
  const kv = new MemoryKV();
  const { env } = makeEnv(kv, exportBody(rows, { digestOverride: "0".repeat(64) }));
  await assert.rejects(
    runBackup(env, { cryptoImpl: webcrypto, now: () => Date.parse("2026-12-12T03:00:00.000Z") }),
    (error) => error.code === "invalid_export",
  );
  assert.equal(kv.values.has(STATE_KEY), false);
  assert.equal([...kv.values.keys()].filter((key) => key.startsWith(GENERATION_PREFIX)).length, 0);
  assert.ok(kv.operations.some(([operation]) => operation === "delete"));
});

test("private run route checks owner header and exposes only generic failures", async () => {
  let backendCalls = 0;
  const recipient = recipientKeys();
  const env = {
    BACKUP_KV: new MemoryKV(),
    BACKUP_RECIPIENT_PUBLIC_JWK: recipient.publicJwk,
    DOMAIN_API: { async fetch() { backendCalls += 1; throw new Error("private backend detail"); } },
  };
  const denied = await worker.fetch(new Request("https://backup.internal/backup/run", { method: "POST" }), env);
  assert.equal(denied.status, 403);
  assert.equal(backendCalls, 0);
  const invalidPath = await worker.fetch(new Request("https://backup.internal/", { method: "POST" }), env);
  assert.equal(invalidPath.status, 404);
  assert.equal(backendCalls, 0);

  const failed = await worker.fetch(new Request("https://backup.internal/backup/run", {
    method: "POST",
    headers: { "x-local-owner-id": OWNER_ID },
  }), env);
  assert.equal(failed.status, 503);
  assert.deepEqual(await failed.json(), { code: "backup_unavailable" });
  assert.equal(backendCalls, 1);
});

test("retains only the seven most recent successful daily generations", async () => {
  const kv = new MemoryKV();
  const now = Date.parse("2026-12-12T03:00:00.000Z");
  const oldEntries = Array.from({ length: 7 }, (_, index) => {
    const committed = now - (index + 1) * 24 * 60 * 60 * 1000;
    return {
      generation: `${committed.toString(36)}-${randomUUID()}`,
      committed_at: new Date(committed).toISOString(),
      chunk_count: 1,
      manifest_iv: "AAAAAAAAAAAAAAAA",
      wrapped_key: Buffer.alloc(256, index + 1).toString("base64url"),
      manifest_sha256: `${index.toString(16)}`.repeat(64),
      manifest_cipher_bytes: 16,
    };
  });
  kv.values.set(STATE_KEY, JSON.stringify({ format: BACKUP_FORMAT, generations: oldEntries }));
  const { env, recipient } = makeEnv(kv, exportBody([{ table: "nodes", record: { id: "newest" } }]));
  await runBackup(env, { cryptoImpl: webcrypto, now: () => now });
  const restored = verifyStoredGeneration(kv, recipient.privateKey);
  assert.equal(restored.state.generations.length, 7);
  assert.equal(restored.manifest.record_count, 1);
  assert.notEqual(restored.state.generations.at(-1).generation, oldEntries.at(-1).generation);
});
