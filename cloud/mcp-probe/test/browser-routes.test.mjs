import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { createBrowserAuth, OWNER_GITHUB_ID } from "../../browser-auth.mjs";
import { createBrowserRoutes, hasReservedBrowserRedirect } from "../src/browser-routes.mjs";
import { FOUNDER_GRAPH_MCP_MODE } from "../src/mcp-mode.mjs";

const ORIGIN = "https://nebula.example.test";
const NOW = 1_800_000_000_000;
const workerConfig = JSON.parse(await readFile(new URL("../wrangler.jsonc", import.meta.url), "utf8"));
const developerVarsExample = await readFile(new URL("../.dev.vars.example", import.meta.url), "utf8");

function fakeKv() {
  const values = new Map();
  return {
    values,
    async get(key, type) { assert.equal(type, "text"); return values.get(key) ?? null; },
    async put(key, value, options) {
      if (options !== undefined) assert.ok(Number.isInteger(options.expirationTtl) && options.expirationTtl > 0);
      values.set(key, value);
    },
    async delete(key) { values.delete(key); },
  };
}

function request(path, { method = "GET", headers = {}, body } = {}) {
  return new Request(`${ORIGIN}${path}`, { method, headers: { host: "nebula.example.test", ...headers }, body });
}

function makeRoutes(writeResponse, nebulaMcpMode) {
  const kv = fakeKv();
  const clients = new Map();
  const created = [];
  const calls = [];
  const oauth = {
    async createClient(info) {
      created.push(info);
      const client = { ...info, clientId: `browser-client-${created.length}` };
      clients.set(client.clientId, client);
      return client;
    },
    async lookupClient(id) { return clients.get(id) ?? null; },
  };
  const projections = {
    "/health": { status: "ok", database: "running", api: "running" },
    "/home": { status: "empty", ideas: [], assets: [] },
    "/graph": { status: "empty", nodes: [], edges: [], truncated: false },
    "/graph/semantic-edges/relation-assertion_ab/provenance": { status: "ready", assertion_id: "relation-assertion_ab", section: null, evidence: [] },
    "/overview": { status: "empty", count_basis: "stored_active_records", counts: {}, recent: [] },
    "/graph-processing": { status: "ready", counts: { pending: 2, leased: 0, succeeded: 3, failed: 1, superseded: 0 } },
    "/deleted-records": { status: "empty", records: [] },
  };
  const env = {
    OAUTH_KV: kv,
    OAUTH_PROVIDER: oauth,
    BROWSER_APP_ORIGIN: ORIGIN,
    ...(nebulaMcpMode === undefined ? {} : { NEBULA_MCP_MODE: nebulaMcpMode }),
    DOMAIN_API: { async fetch(req) {
      calls.push({ url: new URL(req.url), headers: [...req.headers] });
      if (req.method !== "GET" && writeResponse) return writeResponse(req);
      const payload = projections[new URL(req.url).pathname];
      return payload ? Response.json(payload) : new Response(null, { status: 404 });
    } },
    ASSETS: { async fetch() { calls.push({ asset: true }); return new Response("app-shell"); } },
  };
  return { kv, clients, created, calls, routes: createBrowserRoutes(env, { now: () => NOW }) };
}

async function addSession(kv) {
  const response = await createBrowserAuth({ kv, expectedOrigin: ORIGIN, now: () => NOW })
    .issueSession(request("/auth/callback"), OWNER_GITHUB_ID);
  return `__Host-nebula_session=${response.headers.get("set-cookie").match(/=([^;]+)/)[1]}`;
}

test("login creates and reuses one first-party public client with a fixed callback", async () => {
  const { routes, kv, created } = makeRoutes();
  const response = await routes.fetch(request("/auth/login"));
  assert.equal(response.status, 302);
  const target = new URL(response.headers.get("location"));
  assert.equal(target.origin, ORIGIN);
  assert.equal(target.pathname, "/authorize");
  assert.equal(target.searchParams.get("redirect_uri"), `${ORIGIN}/auth/callback`);
  assert.equal(target.searchParams.get("response_type"), "code");
  assert.equal(target.searchParams.get("code_challenge_method"), "S256");
  assert.match(target.searchParams.get("code_challenge"), /^[A-Za-z0-9_-]{43}$/);
  assert.ok(target.searchParams.get("state"));
  assert.equal(created.length, 1);
  assert.deepEqual(created[0].redirectUris, [`${ORIGIN}/auth/callback`]);
  assert.equal(created[0].tokenEndpointAuthMethod, "none");
  assert.deepEqual(created[0].grantTypes, ["authorization_code"]);
  assert.equal(created[0].clientSecret, undefined);
  await routes.fetch(request("/auth/login"));
  assert.equal(created.length, 1);
  assert.equal(kv.values.size, 1);
});

test("reserved browser callback cannot be claimed by dynamic clients", () => {
  assert.equal(hasReservedBrowserRedirect({ redirect_uris: [`${ORIGIN}/auth/callback`] }, ORIGIN), true);
  assert.equal(hasReservedBrowserRedirect({ redirect_uris: [`${ORIGIN}/auth/callback?next=other`] }, ORIGIN), true);
  assert.equal(hasReservedBrowserRedirect({ redirect_uris: ["https://other.example.test/auth/callback"] }, ORIGIN), false);
  assert.equal(hasReservedBrowserRedirect({ redirect_uris: "invalid" }, ORIGIN), false);
});

test("Worker config selects production Founder Graph mode and binds the private domain API", () => {
  assert.deepEqual(workerConfig.assets, { directory: "../../dist", binding: "ASSETS", run_worker_first: true });
  assert.deepEqual(workerConfig.services, [{ binding: "DOMAIN_API", service: "nebula-domain-spike" }]);
  assert.equal(workerConfig.vars.BROWSER_APP_ORIGIN, ORIGIN.replace("nebula.example.test", "nebula-mcp-spike.takehiro-mayu-photo-share.workers.dev"));
  assert.equal(workerConfig.vars.NEBULA_MCP_MODE, FOUNDER_GRAPH_MCP_MODE);
  assert.doesNotMatch(developerVarsExample, /^NEBULA_MCP_MODE=/m);
});

test("browser consent copy names GitHub profile verification and omits private client metadata", async () => {
  const { routes } = makeRoutes();
  await routes.getBrowserClient();
  const html = await routes.renderConsent("browser-client-1", "<bound-handle>");
  assert.match(html, /Nebulaにログイン/);
  assert.match(html, /GitHubの公開プロフィールで本人確認/);
  assert.match(html, /メールアドレスやリポジトリにはアクセスしません/);
  assert.match(html, /&#60;bound-handle&#62;/);
  assert.doesNotMatch(html, /<bound-handle>/);
  assert.equal(await routes.renderConsent("unrelated-client", "handle"), null);
});

test("verified browser callback issues only the opaque session cookie and redirects to the app", async () => {
  const { routes, kv } = makeRoutes();
  await routes.getBrowserClient();
  const upstream = {
    request: { clientId: "browser-client-1" },
    data: { channel: "browser" },
    headers: new Headers({ "set-cookie": "__Host-oauth-upstream=; Path=/; Secure" }),
  };
  const response = await routes.completeBrowserLogin(request("/callback?code=hidden"), OWNER_GITHUB_ID, upstream);
  assert.equal(response.status, 302);
  assert.equal(new URL(response.headers.get("location")).pathname, "/");
  assert.equal(await response.text(), "");
  const setCookies = response.headers.getSetCookie();
  assert.equal(setCookies.length, 2);
  assert.match(setCookies.join("\n"), /__Host-nebula_session=.*; Path=\/; Max-Age=3600; Secure; HttpOnly; SameSite=Lax/);
  assert.doesNotMatch(setCookies.join("\n"), /GitHub|access_token|Bearer/i);
  assert.equal([...kv.values.keys()].filter((key) => key.startsWith("browser-session:v1:")).length, 1);
});

test("non-owner and existing MCP callbacks do not issue browser sessions", async () => {
  const { routes, kv } = makeRoutes();
  await routes.getBrowserClient();
  const browserUpstream = { request: { clientId: "browser-client-1" }, data: { channel: "browser" }, headers: new Headers() };
  await assert.rejects(routes.completeBrowserLogin(request("/callback"), OWNER_GITHUB_ID + 1, browserUpstream), (error) => error.status === 403);
  const mcpUpstream = { request: { clientId: "unrelated-client" }, data: { channel: "mcp" }, headers: new Headers() };
  assert.equal(await routes.completeBrowserLogin(request("/callback"), OWNER_GITHUB_ID, mcpUpstream), null);
  assert.equal([...kv.values.keys()].some((key) => key.startsWith("browser-session:v1:")), false);
});

test("unauthenticated API requests receive JSON 401 without redirects", async () => {
  const { routes } = makeRoutes();
  const response = await routes.fetch(request("/api/home"));
  assert.equal(response.status, 401);
  assert.equal(response.headers.has("location"), false);
  assert.deepEqual(await response.json(), { code: "unauthorized" });
});

test("status, home and graph read only their fixed private service routes", async () => {
  const { routes, calls, kv } = makeRoutes();
  const cookie = await addSession(kv);
  const headers = { cookie };
  const status = await routes.fetch(request("/api/status", { headers }));
  assert.equal(status.status, 200);
  const statusJson = await status.json();
  assert.equal(statusJson.csrf_token.length, 43);
  assert.equal(statusJson.services.database, "running");
  assert.equal(statusJson.services.api, "running");
  assert.equal(statusJson.services.tunnel, "unavailable");
  assert.equal(statusJson.services.chatgpt, "unavailable");
  assert.equal(statusJson.capabilities.service_control, false);
  assert.equal(statusJson.capability, "cloud_readonly");
  assert.equal("counts" in statusJson, false);
  assert.equal(status.headers.get("cache-control"), "no-store");
  assert.deepEqual(await (await routes.fetch(request("/api/home", { headers }))).json(), { status: "empty", ideas: [], assets: [] });
  assert.deepEqual(await (await routes.fetch(request("/api/graph", { headers }))).json(), { status: "empty", nodes: [], edges: [], truncated: false });
  assert.deepEqual(calls.map((item) => item.url.pathname), ["/health", "/home", "/graph"]);
  for (const path of ["/overview", "/graph-processing", "/deleted-records"]) {
    assert.equal((await routes.fetch(request(`/api${path}`, { headers }))).status, 200);
    assert.equal(calls.at(-1).url.pathname, path);
    assert.equal((await routes.fetch(request(`/api${path}`))).status, 401);
    assert.equal((await routes.fetch(request(`/api${path}`, { method: "POST", headers }))).status, 405);
  }
  assert.ok(calls.every((item) => item.url.search === "" && !item.headers.some(([name]) => name === "cookie" || name === "authorization")));
});

test("only the signed-in browser may read a single relationship's provenance", async () => {
  const { routes, calls, kv } = makeRoutes();
  const path = "/api/graph/semantic-edges/relation-assertion_ab/provenance";
  const headers = { cookie: await addSession(kv) };
  assert.equal((await routes.fetch(request(path))).status, 401);
  assert.equal((await routes.fetch(request(path, { method: "POST", headers }))).status, 405);
  for (const id of ["", "a%2Fb", "a%3Fb", "a.b", "a".repeat(201)]) {
    assert.notEqual((await routes.fetch(request(path.replace("relation-assertion_ab", id), { headers }))).status, 200);
  }
  assert.equal(calls.length, 0);
  const result = await routes.fetch(request(path + "?owner_id=other", { headers }));
  assert.equal(result.status, 200);
  assert.equal(result.headers.get("cache-control"), "no-store");
  assert.equal((await result.json()).assertion_id, "relation-assertion_ab");
  assert.equal(calls[0].url.pathname, path.slice(4));
  assert.equal(calls[0].url.search, "");
  assert.deepEqual(calls[0].headers, [["accept", "application/json"]]);
  const missing = await routes.fetch(request(path.replace("relation-assertion_ab", "stale"), { headers }));
  assert.equal(missing.status, 404);
  assert.deepEqual(await missing.json(), { code: "not_found" });
});

test("founder Graph status reports cloud ChatGPT availability without requiring a PC tunnel", async () => {
  const { routes, kv } = makeRoutes(undefined, FOUNDER_GRAPH_MCP_MODE);
  const cookie = await addSession(kv);
  const response = await routes.fetch(request("/api/status", { headers: { cookie } }));
  assert.equal(response.status, 200);
  const status = await response.json();
  assert.equal(status.capability, "cloud");
  assert.equal(status.services.chatgpt, "running");
  assert.equal(status.services.tunnel, "running");
  assert.equal(status.capabilities.service_control, false);
  assert.equal(status.capabilities.pc_tunnel_required, false);
});

test("read-only cloud API returns safe 501 for unsupported operations", async () => {
  const { routes, kv, calls } = makeRoutes();
  const cookie = await addSession(kv);
  const response = await routes.fetch(request("/api/control/start", { headers: { cookie } }));
  assert.equal(response.status, 501);
  assert.deepEqual(await response.json(), { code: "not_implemented" });
  const write = await routes.fetch(request("/api/ideas/idea-1", { method: "PUT", headers: { cookie } }));
  assert.equal(write.status, 403);
  assert.equal(calls.length, 0);
});

test("asset writes require session and CSRF and forward only fixed owner metadata", async () => {
  let forwarded;
  const { routes, kv, calls } = makeRoutes(async (req) => {
    forwarded = req;
    assert.equal(await req.text(), '{"name":"synthetic"}');
    return Response.json({ id: "asset-1", revision: 2, replayed: false, private: "not-forwarded" });
  });
  const cookie = await addSession(kv);
  const session = await createBrowserAuth({ kv, expectedOrigin: ORIGIN, now: () => NOW }).getSession(request("/", { headers: { cookie } }));
  const headers = { cookie, origin: ORIGIN, "x-csrf-token": session.csrfToken, "content-type": "application/json", authorization: "do-not-forward", "x-local-owner-id": "other" };
  const body = '{"name":"synthetic"}';
  assert.equal((await routes.fetch(request("/api/assets/asset-1", { method: "PUT", headers: { "content-type": "application/json" }, body }))).status, 401);
  assert.equal((await routes.fetch(request("/api/assets/asset-1", { method: "PUT", headers: { cookie, "content-type": "application/json" }, body }))).status, 403);
  assert.equal(calls.length, 0);
  const response = await routes.fetch(request("/api/assets/asset-1", { method: "PUT", headers, body }));
  assert.deepEqual(await response.json(), { id: "asset-1", revision: 2, replayed: false });
  assert.equal(forwarded.url, "https://nebula-domain-api/assets/asset-1");
  assert.equal(forwarded.headers.get("x-local-owner-id"), "owner-mvp");
  assert.equal(forwarded.headers.has("cookie"), false);
  assert.equal(forwarded.headers.has("authorization"), false);
  assert.equal(forwarded.headers.has("x-csrf-token"), false);
  for (const action of ["archive", "restore"]) {
    assert.equal((await routes.fetch(request(`/api/records/asset/asset-1/${action}`, { method: "POST", headers, body }))).status, 200);
    assert.equal(new URL(forwarded.url).pathname, `/records/asset/asset-1/${action}`);
  }
  assert.equal((await routes.fetch(request("/api/assets/asset-1", { headers: { cookie } }))).status, 405);
  assert.equal((await routes.fetch(request("/api/records/asset/asset-1/erase", { method: "POST", headers, body }))).status, 501);
});

test("idea edit and lifecycle use the same authenticated CSRF boundary", async () => {
  const paths = [];
  const { routes, kv } = makeRoutes(async req => {
    paths.push(new URL(req.url).pathname);
    assert.equal(req.headers.get("x-local-owner-id"), "owner-mvp");
    assert.equal(req.headers.has("cookie"), false);
    return Response.json({ id: "idea-next", revision: 1, replayed: false });
  });
  const cookie = await addSession(kv);
  const session = await createBrowserAuth({ kv, expectedOrigin: ORIGIN, now: () => NOW }).getSession(request("/", { headers: { cookie } }));
  const headers = { cookie, origin: ORIGIN, "x-csrf-token": session.csrfToken, "content-type": "application/json" };
  assert.equal((await routes.fetch(request("/api/ideas/id", { method: "PUT", headers: { cookie }, body: "{}" }))).status, 403);
  assert.equal(paths.length, 0);
  for (const [path, method] of [["/api/ideas/id", "PUT"], ["/api/records/idea/id/archive", "POST"], ["/api/records/idea/id/restore", "POST"]]) {
    assert.equal((await routes.fetch(request(path, { method, headers, body: "{}" }))).status, 200);
    assert.equal(paths.at(-1), path.slice(4));
  }
});

test("asset write body limits and errors never expose domain details", async () => {
  for (const status of [400, 403, 404, 409, 503, 500]) {
    const { routes, kv, calls } = makeRoutes(async () => Response.json({ detail: "private-error" }, { status }));
    const cookie = await addSession(kv);
    const session = await createBrowserAuth({ kv, expectedOrigin: ORIGIN, now: () => NOW }).getSession(request("/", { headers: { cookie } }));
    const headers = { cookie, origin: ORIGIN, "x-csrf-token": session.csrfToken, "content-type": "application/json" };
    assert.equal((await routes.fetch(request("/api/assets/asset-1", { method: "PUT", headers, body: "x".repeat(32769) }))).status, 400);
    assert.equal(calls.length, 0);
    const response = await routes.fetch(request("/api/assets/asset-1", { method: "PUT", headers, body: "{}" }));
    assert.equal(response.status, status === 500 ? 503 : status);
    assert.doesNotMatch(await response.text(), /private-error/);
    assert.equal(response.headers.get("cache-control"), "no-store");
  }
});

test("logout requires the same-origin CSRF check and never redirects", async () => {
  const { routes, kv } = makeRoutes();
  const cookie = await addSession(kv);
  const session = await createBrowserAuth({ kv, expectedOrigin: ORIGIN, now: () => NOW }).getSession(request("/", { headers: { cookie } }));
  const missing = await routes.fetch(request("/auth/logout", { method: "POST", headers: { cookie, origin: ORIGIN } }));
  assert.equal(missing.status, 403);
  assert.equal(missing.headers.has("location"), false);
  const response = await routes.fetch(request("/auth/logout", { method: "POST", headers: { cookie, origin: ORIGIN, "x-csrf-token": session.csrfToken } }));
  assert.equal(response.status, 204);
  assert.match(response.headers.get("set-cookie"), /Max-Age=0; Secure; HttpOnly; SameSite=Lax/);
});

test("dashboard shell is gated by the owner session while OAuth health stays public", async () => {
  const { routes, kv, calls } = makeRoutes();
  const denied = await routes.fetch(request("/"));
  assert.equal(denied.status, 302);
  assert.equal(new URL(denied.headers.get("location")).pathname, "/auth/login");
  assert.equal(calls.length, 0);
  const cookie = await addSession(kv);
  assert.equal(await (await routes.fetch(request("/", { headers: { cookie } }))).text(), "app-shell");
  assert.equal(await routes.fetch(request("/health")), null);
  assert.equal(calls.filter((item) => item.asset).length, 1);
});

test("browser callback failure page does not echo callback parameters", async () => {
  const { routes } = makeRoutes();
  const response = await routes.fetch(request("/auth/callback?error=access_denied&state=private-state"));
  assert.equal(response.status, 403);
  const body = await response.text();
  assert.match(body, /本人確認を完了できませんでした/);
  assert.doesNotMatch(body, /private-state|access_denied/);
});
