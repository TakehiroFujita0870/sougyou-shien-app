import assert from "node:assert/strict";
import { test } from "node:test";
import { BrowserAuthError, OWNER_GITHUB_ID, createBrowserAuth } from "./browser-auth.mjs";

const ORIGIN = "https://nebula.example.test";
const NOW = 1_800_000_000_000;

function makeKV() {
  const values = new Map();
  return {
    values,
    puts: [],
    deletes: [],
    failGet: false,
    failDelete: false,
    async get(key, type) {
      assert.equal(type, "text");
      if (this.failGet) throw new Error("private backend detail");
      return values.get(key) ?? null;
    },
    async put(key, value, options) {
      this.puts.push({ key, value, options });
      values.set(key, value);
    },
    async delete(key) {
      this.deletes.push(key);
      if (this.failDelete) throw new Error("private backend detail");
      values.delete(key);
    },
  };
}

function request(path = "/", { method = "GET", headers = {} } = {}) {
  return new Request(`${ORIGIN}${path}`, {
    method,
    headers: { host: "nebula.example.test", ...headers },
  });
}

function makeAuth(kv = makeKV(), overrides = {}) {
  return {
    kv,
    auth: createBrowserAuth({
      kv,
      expectedOrigin: ORIGIN,
      now: () => NOW,
      ...overrides,
    }),
  };
}

function tokenFrom(response) {
  const cookie = response.headers.get("set-cookie");
  assert.ok(cookie);
  return cookie.match(/__Host-nebula_session=([A-Za-z0-9_-]+)/)?.[1];
}

async function issue(auth, ownerId = OWNER_GITHUB_ID) {
  return auth.issueSession(request("/callback?code=hidden"), ownerId);
}

test("configuration accepts only canonical HTTPS origins and bounded integer TTLs", () => {
  const kv = makeKV();
  for (const expectedOrigin of ["http://nebula.example.test", `${ORIGIN}/`, `${ORIGIN}/path`, "https://user@nebula.example.test", `${ORIGIN}?q=x`]) {
    assert.throws(() => createBrowserAuth({ kv, expectedOrigin }), TypeError);
  }
  for (const sessionTtlSeconds of [0, 59, 86_401, 1.5, Number.NaN]) {
    assert.throws(() => createBrowserAuth({ kv, expectedOrigin: ORIGIN, sessionTtlSeconds }), TypeError);
  }
});

test("issueSession stores only hashed opaque ID and safe session fields", async () => {
  const { kv, auth } = makeAuth();
  const response = await issue(auth);
  assert.equal(response.status, 204);
  assert.equal(await response.text(), "");
  assert.equal(response.headers.get("cache-control"), "no-store");
  const cookie = response.headers.get("set-cookie");
  assert.match(cookie, /^__Host-nebula_session=[A-Za-z0-9_-]{43}; Path=\/; Max-Age=3600; Secure; HttpOnly; SameSite=Lax$/);
  assert.doesNotMatch(cookie, /Domain=/i);
  assert.equal(kv.puts.length, 1);
  const [{ key, value, options }] = kv.puts;
  assert.match(key, /^browser-session:v1:[a-f0-9]{64}$/);
  assert.equal(options.expirationTtl, 3600);
  assert.equal(key.includes(tokenFrom(response)), false);
  assert.deepEqual(Object.keys(JSON.parse(value)).sort(), ["csrfToken", "expiresAt", "ownerGithubId"]);
  assert.equal(JSON.parse(value).ownerGithubId, OWNER_GITHUB_ID);
  assert.equal(JSON.parse(value).expiresAt, NOW + 3_600_000);
  assert.match(JSON.parse(value).csrfToken, /^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$/);
  assert.equal(response.headers.has("location"), false);
});

test("issueSession rejects a non-owner and a foreign host before writing", async () => {
  const { kv, auth } = makeAuth();
  await assert.rejects(issue(auth, OWNER_GITHUB_ID + 1), (error) => error instanceof BrowserAuthError && error.status === 403);
  const foreign = new Request(`${ORIGIN}/callback`, { headers: { host: "attacker.example.test" } });
  await assert.rejects(auth.issueSession(foreign, OWNER_GITHUB_ID), BrowserAuthError);
  assert.equal(kv.puts.length, 0);
});

test("getSession returns a frozen server-only projection and rejects bad cookies or hosts", async () => {
  const { auth } = makeAuth();
  const issued = await issue(auth);
  const token = tokenFrom(issued);
  const session = await auth.getSession(request("/api/status", { headers: { cookie: `__Host-nebula_session=${token}` } }));
  assert.deepEqual(Object.keys(session).sort(), ["csrfToken", "expiresAt", "githubUserId"]);
  assert.equal(session.githubUserId, OWNER_GITHUB_ID);
  assert.equal(Object.isFrozen(session), true);
  assert.equal(JSON.stringify(session).includes(token), false);
  for (const cookie of [
    "",
    "__Host-nebula_session=bad",
    `__Host-nebula_session=${token}; __Host-nebula_session=${token}`,
    `__Host-nebula_session=${token}; __Host-nebula_session`,
    `__Host-nebula_session =${token}`,
  ]) {
    assert.equal(await auth.getSession(request("/api/status", { headers: { cookie } })), null);
  }
  assert.ok(await auth.getSession(request("/api/status", { headers: { cookie: `theme=dark; __Host-nebula_session=${token}` } })));
  await assert.rejects(auth.getSession(new Request("https://evil.example.test/api/status", { headers: { cookie: `__Host-nebula_session=${token}` } })), BrowserAuthError);
});

test("getSession fails closed for expired, future, malformed, and wrong-owner records", async () => {
  const { kv, auth } = makeAuth();
  const issued = await issue(auth);
  const token = tokenFrom(issued);
  const key = kv.puts[0].key;
  const valid = JSON.parse(kv.values.get(key));
  for (const bad of [
    { ...valid, expiresAt: NOW },
    { ...valid, expiresAt: NOW + 3_600_001 },
    { ...valid, ownerGithubId: OWNER_GITHUB_ID + 1 },
    { ...valid, csrfToken: "bad" },
    { ...valid, extra: true },
  ]) {
    kv.values.set(key, JSON.stringify(bad));
    assert.equal(await auth.getSession(request("/", { headers: { cookie: `__Host-nebula_session=${token}` } })), null);
  }
  kv.values.set(key, "not-json");
  assert.equal(await auth.getSession(request("/", { headers: { cookie: `__Host-nebula_session=${token}` } })), null);
  kv.values.delete(key);
  assert.equal(await auth.getSession(request("/", { headers: { cookie: `__Host-nebula_session=${token}` } })), null);
});

test("KV read failures are sanitized and fail closed", async () => {
  const kv = makeKV();
  const { auth } = makeAuth(kv);
  const issued = await issue(auth);
  const cookie = `__Host-nebula_session=${tokenFrom(issued)}`;
  kv.failGet = true;
  await assert.rejects(auth.getSession(request("/", { headers: { cookie } })), (error) => error.code === "session_store_unavailable" && !error.message.includes("private backend detail"));
});

test("assertMutation requires a write method, exact host and origin, and matching CSRF", async () => {
  const { auth } = makeAuth();
  const response = await issue(auth);
  const token = tokenFrom(response);
  const cookie = `__Host-nebula_session=${token}`;
  const session = await auth.getSession(request("/api/status", { headers: { cookie } }));
  const valid = request("/api/ideas/1", { method: "PUT", headers: { cookie, origin: ORIGIN, "x-csrf-token": session.csrfToken } });
  assert.equal(auth.assertMutation(valid, session), true);
  for (const bad of [
    request("/api/ideas/1", { method: "GET", headers: { cookie, origin: ORIGIN, "x-csrf-token": session.csrfToken } }),
    request("/api/ideas/1", { method: "PUT", headers: { cookie, "x-csrf-token": session.csrfToken } }),
    request("/api/ideas/1", { method: "PUT", headers: { cookie, origin: "https://evil.example.test", "x-csrf-token": session.csrfToken } }),
    request("/api/ideas/1", { method: "PUT", headers: { cookie, origin: ORIGIN, "x-csrf-token": `${session.csrfToken}x` } }),
    request("/api/ideas/1", { method: "PUT", headers: { cookie, origin: ORIGIN, "x-csrf-token": "wrong" } }),
  ]) assert.throws(() => auth.assertMutation(bad, session), BrowserAuthError);
});

test("logout requires mutation validation, deletes by hash, and clears the secure cookie", async () => {
  const { kv, auth } = makeAuth();
  const issued = await issue(auth);
  const token = tokenFrom(issued);
  const cookie = `__Host-nebula_session=${token}`;
  const session = await auth.getSession(request("/", { headers: { cookie } }));
  await assert.rejects(auth.logout(request("/logout", { method: "POST", headers: { cookie, origin: ORIGIN } })), BrowserAuthError);
  assert.equal(kv.deletes.length, 0);
  const response = await auth.logout(request("/logout", { method: "POST", headers: { cookie, origin: ORIGIN, "x-csrf-token": session.csrfToken } }));
  assert.equal(response.status, 204);
  assert.equal(kv.deletes.length, 1);
  assert.equal(kv.deletes[0], kv.puts[0].key);
  assert.match(response.headers.get("set-cookie"), /^__Host-nebula_session=; Path=\/; Max-Age=0; Secure; HttpOnly; SameSite=Lax$/);
  assert.equal(response.headers.get("cache-control"), "no-store");
});

test("logout does not report success or clear the cookie when KV deletion fails", async () => {
  const kv = makeKV();
  const { auth } = makeAuth(kv);
  const issued = await issue(auth);
  const token = tokenFrom(issued);
  const cookie = `__Host-nebula_session=${token}`;
  const session = await auth.getSession(request("/", { headers: { cookie } }));
  kv.failDelete = true;
  await assert.rejects(auth.logout(request("/logout", { method: "POST", headers: { cookie, origin: ORIGIN, "x-csrf-token": session.csrfToken } })), (error) => error.code === "session_store_unavailable");
});
