export const OWNER_GITHUB_ID = 193402234;
export const BROWSER_SESSION_COOKIE = "__Host-nebula_session";

const SESSION_KEY_PREFIX = "browser-session:v1:";
const TOKEN_RE = /^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$/;
const TOKEN_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_";
const RECORD_KEYS = ["csrfToken", "expiresAt", "ownerGithubId"];
const WRITE_METHODS = new Set(["POST", "PUT", "PATCH", "DELETE"]);

export class BrowserAuthError extends Error {
  constructor(code, status = 403) {
    super(code);
    this.name = "BrowserAuthError";
    this.code = code;
    this.status = status;
  }
}

export function createBrowserAuth({ kv, expectedOrigin, sessionTtlSeconds = 3600, now = Date.now, cryptoImpl = globalThis.crypto }) {
  const origin = canonicalOrigin(expectedOrigin);
  if (!kv || typeof kv.get !== "function" || typeof kv.put !== "function" || typeof kv.delete !== "function") throw new TypeError("kv must support get, put, and delete");
  if (!Number.isInteger(sessionTtlSeconds) || sessionTtlSeconds < 60 || sessionTtlSeconds > 86_400) throw new TypeError("sessionTtlSeconds is outside the supported range");
  if (typeof now !== "function" || !cryptoImpl?.getRandomValues || !cryptoImpl?.subtle?.digest) throw new TypeError("secure clock and Web Crypto are required");
  const host = new URL(origin).host.toLowerCase();

  async function sessionKey(sessionId) {
    try {
      const digest = new Uint8Array(await cryptoImpl.subtle.digest("SHA-256", new TextEncoder().encode(sessionId)));
      return SESSION_KEY_PREFIX + [...digest].map((byte) => byte.toString(16).padStart(2, "0")).join("");
    } catch {
      throw new BrowserAuthError("session_crypto_unavailable", 503);
    }
  }

  function randomToken() {
    try {
      const bytes = cryptoImpl.getRandomValues(new Uint8Array(32));
      let encoded = "";
      for (let i = 0; i < bytes.length; i += 3) {
        const a = bytes[i];
        const b = bytes[i + 1];
        const c = bytes[i + 2];
        encoded += TOKEN_ALPHABET[a >> 2] + TOKEN_ALPHABET[((a & 3) << 4) | ((b ?? 0) >> 4)];
        if (i + 1 < bytes.length) encoded += TOKEN_ALPHABET[((b & 15) << 2) | ((c ?? 0) >> 6)];
        if (i + 2 < bytes.length) encoded += TOKEN_ALPHABET[c & 63];
      }
      return encoded;
    } catch {
      throw new BrowserAuthError("session_crypto_unavailable", 503);
    }
  }

  function assertRequestHost(request) {
    let url;
    try { url = new URL(request.url); } catch { throw new BrowserAuthError("request_origin_invalid"); }
    const requestHost = request.headers?.get("host");
    if (url.origin !== origin || url.username || url.password || !requestHost || requestHost.toLowerCase() !== host) {
      throw new BrowserAuthError("request_origin_invalid");
    }
  }

  function cookieSessionId(request) {
    const header = request.headers?.get("cookie");
    if (!header) return null;
    let found = null;
    let count = 0;
    for (const part of header.split(";")) {
      const segment = part.trim();
      if (segment === BROWSER_SESSION_COOKIE) return null;
      const equals = segment.indexOf("=");
      if (equals < 0) continue;
      const name = segment.slice(0, equals);
      if (name === BROWSER_SESSION_COOKIE) {
        count += 1;
        found = segment.slice(equals + 1).trim();
      } else if (name.trim() === BROWSER_SESSION_COOKIE) {
        return null;
      }
    }
    return count === 1 && TOKEN_RE.test(found ?? "") ? found : null;
  }

  function validRecord(record, currentTime) {
    if (!record || typeof record !== "object" || Array.isArray(record)) return false;
    const keys = Object.keys(record).sort();
    if (keys.length !== RECORD_KEYS.length || keys.some((key, i) => key !== RECORD_KEYS[i])) return false;
    return record.ownerGithubId === OWNER_GITHUB_ID
      && typeof record.csrfToken === "string" && TOKEN_RE.test(record.csrfToken)
      && Number.isSafeInteger(record.expiresAt) && record.expiresAt > currentTime
      && record.expiresAt <= currentTime + sessionTtlSeconds * 1000;
  }

  async function readStoredSession(request) {
    assertRequestHost(request);
    const sessionId = cookieSessionId(request);
    if (!sessionId) return null;
    const key = await sessionKey(sessionId);
    let raw;
    try { raw = await kv.get(key, "text"); } catch { throw new BrowserAuthError("session_store_unavailable", 503); }
    if (typeof raw !== "string") return null;
    let record;
    try { record = JSON.parse(raw); } catch { return null; }
    const currentTime = now();
    if (!Number.isSafeInteger(currentTime) || !validRecord(record, currentTime)) return null;
    return { sessionId, key, session: Object.freeze({ githubUserId: OWNER_GITHUB_ID, csrfToken: record.csrfToken, expiresAt: record.expiresAt }) };
  }

  function assertMutation(request, session) {
    assertRequestHost(request);
    const currentTime = now();
    if (!Number.isSafeInteger(currentTime) || currentTime < 0 || !session || session.githubUserId !== OWNER_GITHUB_ID
      || !TOKEN_RE.test(session.csrfToken ?? "") || !Number.isSafeInteger(session.expiresAt)
      || session.expiresAt <= currentTime || session.expiresAt > currentTime + sessionTtlSeconds * 1000) {
      throw new BrowserAuthError("session_required", 401);
    }
    const method = request.method?.toUpperCase();
    const requestOrigin = request.headers?.get("origin");
    const suppliedToken = request.headers?.get("x-csrf-token") ?? "";
    if (!WRITE_METHODS.has(method) || requestOrigin !== origin || suppliedToken.length > 128 || !constantTimeEqual(suppliedToken, session.csrfToken)) {
      throw new BrowserAuthError("mutation_forbidden");
    }
    return true;
  }

  async function issueSession(request, verifiedGithubId) {
    assertRequestHost(request);
    if (verifiedGithubId !== OWNER_GITHUB_ID) throw new BrowserAuthError("owner_required", 403);
    const currentTime = now();
    if (!Number.isSafeInteger(currentTime) || currentTime < 0 || currentTime + sessionTtlSeconds * 1000 > Number.MAX_SAFE_INTEGER) {
      throw new BrowserAuthError("session_clock_invalid", 503);
    }
    const sessionId = randomToken();
    const csrfToken = randomToken();
    const key = await sessionKey(sessionId);
    const record = JSON.stringify({ ownerGithubId: OWNER_GITHUB_ID, csrfToken, expiresAt: currentTime + sessionTtlSeconds * 1000 });
    try { await kv.put(key, record, { expirationTtl: sessionTtlSeconds }); } catch { throw new BrowserAuthError("session_store_unavailable", 503); }
    return new Response(null, { status: 204, headers: { "cache-control": "no-store", "set-cookie": sessionCookie(sessionId, sessionTtlSeconds) } });
  }

  async function getSession(request) {
    const stored = await readStoredSession(request);
    return stored?.session ?? null;
  }

  async function logout(request) {
    const stored = await readStoredSession(request);
    if (!stored) throw new BrowserAuthError("session_required", 401);
    assertMutation(request, stored.session);
    // KV deletion is eventually consistent; the TTL remains the upper bound for session lifetime.
    try { await kv.delete(stored.key); } catch { throw new BrowserAuthError("session_store_unavailable", 503); }
    return new Response(null, { status: 204, headers: { "cache-control": "no-store", "set-cookie": clearSessionCookie() } });
  }

  return Object.freeze({ issueSession, getSession, assertMutation, logout });
}

function canonicalOrigin(value) {
  if (typeof value !== "string") throw new TypeError("expectedOrigin must be an HTTPS origin");
  let parsed;
  try { parsed = new URL(value); } catch { throw new TypeError("expectedOrigin must be an HTTPS origin"); }
  if (parsed.protocol !== "https:" || parsed.origin !== value || parsed.username || parsed.password || parsed.pathname !== "/" || parsed.search || parsed.hash) {
    throw new TypeError("expectedOrigin must be a canonical HTTPS origin");
  }
  return parsed.origin;
}

function constantTimeEqual(actual, expected) {
  let difference = actual.length ^ expected.length;
  for (let i = 0; i < expected.length; i += 1) difference |= (actual.charCodeAt(i) || 0) ^ expected.charCodeAt(i);
  return difference === 0;
}

function sessionCookie(sessionId, ttl) {
  return `${BROWSER_SESSION_COOKIE}=${sessionId}; Path=/; Max-Age=${ttl}; Secure; HttpOnly; SameSite=Lax`;
}

function clearSessionCookie() {
  return `${BROWSER_SESSION_COOKIE}=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Lax`;
}
