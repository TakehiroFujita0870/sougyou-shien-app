import { Buffer } from "node:buffer";
import {
  createDecipheriv,
  createHash,
  createPrivateKey,
  privateDecrypt,
  randomUUID,
} from "node:crypto";
import { link, open, readFile, stat, unlink } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { TableProof, V2_FORMAT, V2_TABLES } from "../src/export-format.mjs";

const FORMAT = "nebula-backup-v1";
const OWNER = "owner-mvp";
const MAX_EXPORT_BYTES = 32 * 1024 * 1024;
const MAX_LINE_BYTES = 256 * 1024;
const MAX_RECORDS = 100_000;
const TABLES = new Set([
  "nodes",
  "relationships",
  "runtime_nodes",
  "runtime_relationships",
  "aggregate_snapshots",
  "runtime_receipts",
  "import_chunks",
  "schema_definitions",
]);
const V2_TABLE_SET = new Set(V2_TABLES);
const GENERATION_RE = /^[a-z0-9]{1,12}-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function invalid() {
  throw new Error("invalid_backup");
}

function digest(bytes) {
  return createHash("sha256").update(bytes).digest("hex");
}

function decodeBase64url(value, expectedBytes) {
  if (typeof value !== "string" || !/^[A-Za-z0-9_-]+$/.test(value)) invalid();
  const bytes = Buffer.from(value, "base64url");
  if (expectedBytes !== undefined && bytes.byteLength !== expectedBytes) invalid();
  return bytes;
}

function decryptAesGcm(ciphertext, aesKey, ivText, aad) {
  const iv = decodeBase64url(ivText, 12);
  if (ciphertext.byteLength < 16) invalid();
  const decipher = createDecipheriv("aes-256-gcm", aesKey, iv);
  decipher.setAAD(Buffer.from(aad, "utf8"));
  decipher.setAuthTag(ciphertext.subarray(ciphertext.byteLength - 16));
  return Buffer.concat([decipher.update(ciphertext.subarray(0, -16)), decipher.final()]);
}

function parseLine(line) {
  if (line.byteLength === 0 || line.byteLength > MAX_LINE_BYTES || line.at(-1) === 0x0d) invalid();
  try {
    const frame = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(line));
    if (!frame || typeof frame !== "object" || Array.isArray(frame)) invalid();
    return frame;
  } catch {
    invalid();
  }
}

function matchesCounts(actual, expected, tables = TABLES) {
  if (!expected || typeof expected !== "object" || Array.isArray(expected)) return false;
  for (const [table, count] of Object.entries(expected)) {
    if (!tables.has(table) || !Number.isSafeInteger(count) || count < 0 || count !== (actual[table] ?? 0)) return false;
  }
  return Object.entries(actual).every(([table, count]) => expected[table] === count);
}

async function loadPrivateKey(path) {
  const info = await stat(path);
  if (process.platform !== "win32" && (info.mode & 0o077) !== 0) invalid();
  const contents = await readFile(path, "utf8");
  let key;
  if (contents.trimStart().startsWith("{")) {
    const jwk = JSON.parse(contents);
    if (!jwk || jwk.kty !== "RSA" || typeof jwk.d !== "string") invalid();
    key = createPrivateKey({ key: jwk, format: "jwk" });
  } else {
    key = createPrivateKey(contents);
  }
  if (key.asymmetricKeyType !== "rsa") invalid();
  return key;
}

async function writeAll(file, bytes) {
  let offset = 0;
  while (offset < bytes.byteLength) {
    const { bytesWritten } = await file.write(bytes, offset, bytes.byteLength - offset, null);
    if (bytesWritten < 1) invalid();
    offset += bytesWritten;
  }
}

export async function verifyBackupDirectory({ directory, privateKeyPath, outputPath, generation } = {}) {
  if (typeof directory !== "string" || typeof privateKeyPath !== "string" || typeof outputPath !== "string") invalid();
  const sourceDir = resolve(directory);
  const targetPath = resolve(outputPath);
  const state = JSON.parse(await readFile(join(sourceDir, "pointer.json"), "utf8"));
  if (!state || state.format !== FORMAT || !Array.isArray(state.generations) || state.generations.length < 1 || state.generations.length > 7) invalid();
  const entry = generation
    ? state.generations.find((item) => item?.generation === generation)
    : state.generations[0];
  if (!entry || !GENERATION_RE.test(entry.generation) || !Number.isSafeInteger(entry.chunk_count)
    || entry.chunk_count < 1 || entry.chunk_count > 32 || !/^[a-f0-9]{64}$/.test(entry.manifest_sha256)
    || !Number.isSafeInteger(entry.manifest_cipher_bytes) || entry.manifest_cipher_bytes < 16) invalid();
  const privateKey = await loadPrivateKey(resolve(privateKeyPath));
  const aesKey = privateDecrypt(
    { key: privateKey, oaepHash: "sha256" },
    decodeBase64url(entry.wrapped_key),
  );
  if (aesKey.byteLength !== 32) invalid();

  const generationPrefix = `nebula-backup/v1/g/${entry.generation}/`;
  const manifestCiphertext = await readFile(join(sourceDir, "manifest.bin"));
  if (manifestCiphertext.byteLength !== entry.manifest_cipher_bytes || digest(manifestCiphertext) !== entry.manifest_sha256) invalid();
  const manifest = JSON.parse(decryptAesGcm(
    manifestCiphertext,
    aesKey,
    entry.manifest_iv,
    `${FORMAT}|${entry.generation}|manifest`,
  ).toString("utf8"));
  if (!manifest || manifest.format !== FORMAT || manifest.owner_id !== OWNER || manifest.generation !== entry.generation
    || manifest.chunk_count !== entry.chunk_count || !Array.isArray(manifest.chunks) || manifest.chunks.length !== entry.chunk_count
    || !Number.isSafeInteger(manifest.record_count) || manifest.record_count < 0 || manifest.record_count > MAX_RECORDS
    || !Number.isSafeInteger(manifest.plain_bytes) || manifest.plain_bytes < 1 || manifest.plain_bytes > MAX_EXPORT_BYTES
    || !/^[a-f0-9]{64}$/.test(manifest.records_sha256)) invalid();

  const seenIvs = new Set([entry.manifest_iv]);
  const recordDigest = createHash("sha256");
  const tableCounts = Object.create(null);
  const temporaryPath = join(dirname(targetPath), `.${basename(targetPath)}.partial-${randomUUID()}`);
  let file;
  let totalBytes = 0;
  let carry = Buffer.alloc(0);
  let stage = 0;
  let tableProof;
  let frameCount = 0;
  let recordCount = 0;
  let trailer;
  let outputCreated = false;
  try {
    file = await open(temporaryPath, "wx", 0o600);

    async function acceptLine(line) {
      if (++frameCount > MAX_RECORDS || trailer) invalid();
      const frame = parseLine(line);
      if (stage === 0) {
        if (frame.type !== "header" || ![FORMAT, V2_FORMAT].includes(frame.format) || frame.owner_id !== OWNER) invalid();
        if (frame.format === V2_FORMAT) {
          tableProof = new TableProof();
          Object.assign(tableCounts, tableProof.counts);
        }
        stage = 1;
      } else if (frame.type === "record") {
        if (!(tableProof ? tableProof.add(frame.table, line) : TABLES.has(frame.table)) || !frame.record || typeof frame.record !== "object" || Array.isArray(frame.record)
          || ++recordCount > MAX_RECORDS) invalid();
        recordDigest.update(line);
        recordDigest.update("\n");
        tableCounts[frame.table] = (tableCounts[frame.table] ?? 0) + 1;
      } else if (frame.type === "trailer") {
        if (!Number.isSafeInteger(frame.record_count) || frame.record_count !== recordCount
          || !/^[a-f0-9]{64}$/.test(frame.records_sha256)
          || !(tableProof ? tableProof.matches(frame.table_counts, frame.table_sha256) : matchesCounts(tableCounts, frame.table_counts))
          || recordDigest.digest("hex") !== frame.records_sha256) invalid();
        trailer = frame;
      } else {
        invalid();
      }
    }

    for (let index = 0; index < manifest.chunks.length; index += 1) {
      const chunk = manifest.chunks[index];
      const key = `${generationPrefix}chunk/${String(index).padStart(2, "0")}`;
      if (!chunk || chunk.index !== index || chunk.key !== key || !/^[A-Za-z0-9_-]{16}$/.test(chunk.iv)
        || seenIvs.has(chunk.iv) || !Number.isSafeInteger(chunk.plain_bytes) || chunk.plain_bytes < 1
        || chunk.plain_bytes > 1024 * 1024 || chunk.cipher_bytes !== chunk.plain_bytes + 16
        || !/^[a-f0-9]{64}$/.test(chunk.plain_sha256) || !/^[a-f0-9]{64}$/.test(chunk.cipher_sha256)) invalid();
      seenIvs.add(chunk.iv);
      const encrypted = await readFile(join(sourceDir, `chunk-${String(index).padStart(2, "0")}.bin`));
      if (encrypted.byteLength !== chunk.cipher_bytes || digest(encrypted) !== chunk.cipher_sha256) invalid();
      const clear = decryptAesGcm(encrypted, aesKey, chunk.iv, `${FORMAT}|${entry.generation}|chunk|${index}`);
      if (clear.byteLength !== chunk.plain_bytes || digest(clear) !== chunk.plain_sha256) invalid();
      totalBytes += clear.byteLength;
      if (totalBytes > MAX_EXPORT_BYTES) invalid();
      await writeAll(file, clear);

      let offset = 0;
      while (offset < clear.byteLength) {
        const newline = clear.indexOf(0x0a, offset);
        if (newline < 0) {
          const part = clear.subarray(offset);
          if (carry.byteLength + part.byteLength > MAX_LINE_BYTES) invalid();
          carry = carry.byteLength ? Buffer.concat([carry, part]) : Buffer.from(part);
          break;
        }
        const part = clear.subarray(offset, newline);
        const line = carry.byteLength ? Buffer.concat([carry, part]) : part;
        if (line.byteLength > MAX_LINE_BYTES) invalid();
        carry = Buffer.alloc(0);
        await acceptLine(line);
        offset = newline + 1;
      }
    }

    if (totalBytes !== manifest.plain_bytes || carry.byteLength !== 0 || stage !== 1 || !trailer
      || recordCount !== manifest.record_count || trailer.records_sha256 !== manifest.records_sha256
      || !matchesCounts(tableCounts, manifest.table_counts, tableProof ? V2_TABLE_SET : TABLES)) invalid();
    await file.sync();
    await file.close();
    file = undefined;
    // Same-directory hard link publishes the fully verified private inode
    // atomically, refusing an existing destination without a partial copy.
    await link(temporaryPath, targetPath);
    outputCreated = true;
    await unlink(temporaryPath);
    return {
      generation: entry.generation,
      record_count: recordCount,
      table_counts: tableCounts,
      records_sha256: trailer.records_sha256,
      plain_bytes: totalBytes,
    };
  } catch {
    try { await file?.close(); } catch { /* Keep the original safe failure only. */ }
    try { await unlink(temporaryPath); } catch { /* The temporary file may not exist. */ }
    if (outputCreated) {
      try { await unlink(targetPath); } catch { /* The file is private to this invocation. */ }
    }
    throw new Error("backup_verification_failed");
  }
}

function parseArgs(args) {
  const options = {};
  for (let index = 0; index < args.length; index += 1) {
    const flag = args[index];
    if (!["--directory", "--private-key", "--output", "--generation"].includes(flag) || !args[index + 1]) invalid();
    const key = { "--directory": "directory", "--private-key": "privateKeyPath", "--output": "outputPath", "--generation": "generation" }[flag];
    if (options[key]) invalid();
    options[key] = args[index + 1];
    index += 1;
  }
  return options;
}

const isCli = process.argv[1] && pathToFileURL(resolve(process.argv[1])).href === import.meta.url;
if (isCli) {
  try {
    const result = await verifyBackupDirectory(parseArgs(process.argv.slice(2)));
    process.stdout.write(`${JSON.stringify(result)}\n`);
  } catch {
    process.stderr.write("backup verification failed\n");
    process.exitCode = 1;
  }
}
