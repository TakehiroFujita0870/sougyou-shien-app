import { BrowserAuthError, createBrowserAuth, OWNER_GITHUB_ID } from "../../browser-auth.mjs";
import { FOUNDER_GRAPH_MCP_MODE } from "./mcp-mode.mjs";

const CLIENT_KEY = "nebula:browser-oauth-client:v1";
const CLIENT_NAME = "Nebula browser";
const CALLBACK_PATH = "/auth/callback";
const REDIRECT_PATH = "/authorize";
const AUTHORIZATION_CODE = "authorization_code";
const browserClientPromises = new WeakMap();

export function hasReservedBrowserRedirect(metadata, expectedOrigin) {
  const uris = metadata?.redirect_uris;
  if (!Array.isArray(uris)) return false;
  return uris.some((value) => {
    if (typeof value !== "string") return false;
    try {
      const url = new URL(value);
      return url.origin === expectedOrigin && url.pathname === CALLBACK_PATH;
    } catch { return false; }
  });
}

export async function createPkcePair(cryptoImpl = globalThis.crypto) {
  if (!cryptoImpl?.getRandomValues || !cryptoImpl?.subtle?.digest) throw new BrowserAuthError("session_crypto_unavailable", 503);
  const bytes = cryptoImpl.getRandomValues(new Uint8Array(32));
  const verifier = base64url(bytes);
  const digest = new Uint8Array(await cryptoImpl.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
  return { verifier, challenge: base64url(digest) };
}

export function createBrowserRoutes(env, { now = Date.now, cryptoImpl = globalThis.crypto } = {}) {
  const origin = env.BROWSER_APP_ORIGIN;
  const expected = new URL(origin);
  if (expected.protocol !== "https:" || expected.origin !== origin || expected.pathname !== "/" || expected.search || expected.hash) {
    throw new TypeError("BROWSER_APP_ORIGIN must be a canonical HTTPS origin");
  }
  const host = expected.host.toLowerCase();
  const callbackUri = new URL(CALLBACK_PATH, origin).href;
  const oauth = env.OAUTH_PROVIDER;
  const kv = env.OAUTH_KV;
  const auth = createBrowserAuth({ kv, expectedOrigin: origin, now, cryptoImpl });

  function assertRequestHost(request) {
    let url;
    try { url = new URL(request.url); } catch { throw new BrowserAuthError("request_origin_invalid"); }
    const requestHost = request.headers.get("host");
    if (url.origin !== origin || !requestHost || requestHost.toLowerCase() !== host) throw new BrowserAuthError("request_origin_invalid");
  }

  function matchesBrowserClient(client) {
    return Boolean(client && client.clientName === CLIENT_NAME && client.clientSecret === undefined
      && client.tokenEndpointAuthMethod === "none" && client.redirectUris?.length === 1
      && client.redirectUris[0] === callbackUri && client.grantTypes?.length === 1
      && client.grantTypes[0] === AUTHORIZATION_CODE && client.responseTypes?.length === 1
      && client.responseTypes[0] === "code");
  }

  async function createClientOnce() {
    const storedId = await kv.get(CLIENT_KEY, "text");
    if (typeof storedId === "string" && storedId.length > 0) {
      const stored = await oauth.lookupClient(storedId);
      if (!matchesBrowserClient(stored) || stored.clientId !== storedId) throw new BrowserAuthError("browser_client_unavailable", 503);
      return stored;
    }
    const created = await oauth.createClient({
      clientName: CLIENT_NAME,
      redirectUris: [callbackUri],
      tokenEndpointAuthMethod: "none",
      grantTypes: [AUTHORIZATION_CODE],
      responseTypes: ["code"],
    });
    if (!matchesBrowserClient(created) || typeof created.clientId !== "string" || !created.clientId) {
      throw new BrowserAuthError("browser_client_unavailable", 503);
    }
    await kv.put(CLIENT_KEY, created.clientId);
    return created;
  }

  function getBrowserClient() {
    let pending = browserClientPromises.get(kv);
    if (!pending) {
      pending = createClientOnce();
      browserClientPromises.set(kv, pending);
      pending.catch(() => { if (browserClientPromises.get(kv) === pending) browserClientPromises.delete(kv); });
    }
    return pending;
  }

  async function isBrowserClient(clientId) {
    if (typeof clientId !== "string" || !clientId) return false;
    return matchesBrowserClient(await oauth.lookupClient(clientId));
  }

  async function renderConsent(clientId, handle) {
    if (!await isBrowserClient(clientId)) return null;
    return "<!doctype html><html lang=\"ja\"><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">" +
      "<title>Nebulaへのログイン</title><main><h1>Nebulaにログイン</h1>" +
      "<p>GitHubの公開プロフィールで本人確認し、Nebulaを開きます。</p>" +
      "<p>メールアドレスやリポジトリにはアクセスしません。</p>" +
      "<form method=\"post\" action=\"/authorize\"><input type=\"hidden\" name=\"handle\" value=\"" + escapeHtml(handle) + "\">" +
      "<button name=\"decision\" value=\"approve\">GitHubで続ける</button> " +
      "<button name=\"decision\" value=\"deny\">キャンセル</button></form></main></html>";
  }

  async function startLogin(request) {
    assertRequestHost(request);
    if (await auth.getSession(request)) return redirect(new URL("/", origin).href);
    const client = await getBrowserClient();
    const { challenge } = await createPkcePair(cryptoImpl);
    const target = new URL(REDIRECT_PATH, origin);
    target.searchParams.set("response_type", "code");
    target.searchParams.set("client_id", client.clientId);
    target.searchParams.set("redirect_uri", callbackUri);
    target.searchParams.set("state", base64url(cryptoImpl.getRandomValues(new Uint8Array(32))));
    target.searchParams.set("code_challenge", challenge);
    target.searchParams.set("code_challenge_method", "S256");
    return redirect(target.href);
  }

  async function completeBrowserLogin(request, githubUserId, upstream) {
    if (upstream?.data?.channel !== "browser") return null;
    if (!await isBrowserClient(upstream.request?.clientId)) throw new BrowserAuthError("browser_client_unavailable", 503);
    if (githubUserId !== OWNER_GITHUB_ID) throw new BrowserAuthError("owner_required", 403);
    const sessionResponse = await auth.issueSession(request, githubUserId);
    const sessionCookie = sessionResponse.headers.get("set-cookie");
    if (!sessionCookie) throw new BrowserAuthError("session_issue_failed", 503);
    const headers = new Headers(upstream.headers);
    headers.append("set-cookie", sessionCookie);
    headers.set("location", new URL("/", origin).href);
    headers.set("cache-control", "no-store");
    headers.set("referrer-policy", "no-referrer");
    return new Response(null, { status: 302, headers });
  }

  async function readDomain(path, { allowMissing = false } = {}) {
    let response;
    try { response = await env.DOMAIN_API.fetch(new Request(`https://nebula-domain-api${path}`, { headers: { accept: "application/json" } })); }
    catch { throw new BrowserAuthError("domain_api_unavailable", 503); }
    if (allowMissing && response.status === 404) throw new BrowserAuthError("not_found", 404);
    if (!response.ok) throw new BrowserAuthError("domain_api_unavailable", 503);
    try { return await response.json(); } catch { throw new BrowserAuthError("domain_api_unavailable", 503); }
  }

  async function writeAsset(request, path) {
    if (request.headers.get("content-type")?.split(";", 1)[0].trim().toLowerCase() !== "application/json") {
      return json({ code: "invalid_request" }, 400);
    }
    const reader = request.body?.getReader();
    if (!reader) return json({ code: "invalid_request" }, 400);
    const chunks = [];
    let size = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > 32 * 1024) {
        await reader.cancel().catch(() => {});
        return json({ code: "invalid_request" }, 400);
      }
      chunks.push(value);
    }
    const body = new Uint8Array(size);
    let offset = 0;
    for (const chunk of chunks) { body.set(chunk, offset); offset += chunk.byteLength; }
    let response;
    try {
      response = await env.DOMAIN_API.fetch(new Request(`https://nebula-domain-api${path}`, {
        method: request.method,
        headers: { "content-type": "application/json", accept: "application/json", "x-local-owner-id": "owner-mvp" },
        body,
      }));
    } catch { throw new BrowserAuthError("domain_api_unavailable", 503); }
    let result;
    try { result = await response.json(); } catch { throw new BrowserAuthError("domain_api_unavailable", 503); }
    if (!response.ok) {
      const codes = new Map([[400, "invalid_request"], [403, "forbidden"], [404, "not_found"], [409, "conflict"], [503, "unavailable"]]);
      return json({ code: codes.get(response.status) ?? "unavailable" }, codes.has(response.status) ? response.status : 503);
    }
    if (typeof result?.id !== "string" || !Number.isSafeInteger(result.revision) || result.revision < 1 || typeof result.replayed !== "boolean") {
      throw new BrowserAuthError("domain_api_unavailable", 503);
    }
    return json({ id: result.id, revision: result.revision, replayed: result.replayed });
  }

  async function api(request) {
    const session = await auth.getSession(request);
    if (!session) return json({ code: "unauthorized" }, 401);
    const path = new URL(request.url).pathname;
    if (path === "/api/status") {
      if (request.method !== "GET") return json({ code: "method_not_allowed" }, 405);
      const health = await readDomain("/health");
      if (health?.status !== "ok" || health.database !== "running" || health.api !== "running") {
        throw new BrowserAuthError("domain_api_unavailable", 503);
      }
      const founderGraphEnabled = env.NEBULA_MCP_MODE === FOUNDER_GRAPH_MCP_MODE;
      const chatgpt = founderGraphEnabled ? "running" : "unavailable";
      return json({
        controller: "running",
        csrf_token: session.csrfToken,
        // The existing dashboard displays its `tunnel` slot as ChatGPT connection status.
        // In cloud mode that hosted route is running without a PC tunnel.
        services: { database: health.database, api: health.api, tunnel: chatgpt, chatgpt, intent: "unavailable" },
        capability: founderGraphEnabled ? "cloud" : "cloud_readonly",
        capabilities: { service_control: false, pc_tunnel_required: false },
      });
    }
    const provenance = /^\/api\/graph\/semantic-edges\/[A-Za-z0-9_-]{1,200}\/provenance$/.test(path);
    if (provenance || ["/api/home", "/api/graph", "/api/overview", "/api/graph-processing", "/api/deleted-records"].includes(path)) {
      if (request.method !== "GET") return json({ code: "method_not_allowed" }, 405);
      return json(await readDomain(path.slice("/api".length), { allowMissing: provenance }));
    }
    if (["POST", "PUT", "PATCH", "DELETE"].includes(request.method.toUpperCase())) auth.assertMutation(request, session);
    const editAsset = /^\/api\/assets\/[^/]+$/.test(path);
    const lifecycleAsset = /^\/api\/records\/asset\/[^/]+\/(?:archive|restore)$/.test(path);
    const editIdea = /^\/api\/ideas\/[^/]+$/.test(path);
    const lifecycleIdea = /^\/api\/records\/idea\/[^/]+\/(?:archive|restore)$/.test(path);
    if (editAsset || lifecycleAsset || editIdea || lifecycleIdea) {
      if (request.method !== (editAsset || editIdea ? "PUT" : "POST")) return json({ code: "method_not_allowed" }, 405);
      return await writeAsset(request, path.slice("/api".length));
    }
    return json({ code: "not_implemented" }, 501);
  }

  async function fetch(request) {
    const url = new URL(request.url);
    if (url.pathname === "/health" || url.pathname === "/authorize" || url.pathname === "/callback") return null;
    try {
      if (url.pathname === "/auth/login") {
        if (request.method !== "GET") return json({ code: "method_not_allowed" }, 405);
        return await startLogin(request);
      }
      if (url.pathname === "/auth/logout") {
        if (request.method !== "POST") return json({ code: "method_not_allowed" }, 405);
        return await auth.logout(request);
      }
      if (url.pathname === CALLBACK_PATH) {
        if (request.method !== "GET") return json({ code: "method_not_allowed" }, 405);
        const denied = url.searchParams.has("error");
        return htmlResponse("<!doctype html><html lang=\"ja\"><meta charset=\"utf-8\"><title>ログイン</title><main><h1>本人確認を完了できませんでした</h1><p>もう一度ログインしてください。</p></main></html>", denied ? 403 : 400);
      }
      if (url.pathname.startsWith("/api/")) return await api(request);
      if (url.pathname.startsWith("/auth/")) return json({ code: "not_found" }, 404);
      const session = await auth.getSession(request);
      if (!session) return redirect(new URL("/auth/login", origin).href);
      if (!env.ASSETS || typeof env.ASSETS.fetch !== "function") throw new BrowserAuthError("assets_unavailable", 503);
      return await env.ASSETS.fetch(request);
    } catch (error) {
      return errorResponse(error);
    }
  }

  return Object.freeze({ fetch, getBrowserClient, isBrowserClient, renderConsent, completeBrowserLogin });
}

function base64url(bytes) {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/=/g, "").replace(/\+/g, "-").replace(/\//g, "_");
}

function escapeHtml(value) {
  return String(value).replace(/[&<>"']/g, (character) => "&#" + character.charCodeAt(0) + ";");
}

function redirect(location) {
  return new Response(null, { status: 302, headers: { location, "cache-control": "no-store", "referrer-policy": "no-referrer" } });
}

function json(value, status = 200) {
  return Response.json(value, { status, headers: { "cache-control": "no-store", "x-content-type-options": "nosniff" } });
}

function htmlResponse(html, status) {
  return new Response(html, { status, headers: {
    "content-type": "text/html; charset=utf-8", "cache-control": "no-store",
    "content-security-policy": "default-src 'none'; base-uri 'none'; frame-ancestors 'none'",
    "x-frame-options": "DENY", "x-content-type-options": "nosniff", "referrer-policy": "no-referrer",
  } });
}

function errorResponse(error) {
  const status = error instanceof BrowserAuthError ? error.status : 500;
  if (status === 404) return json({ code: "not_found" }, 404);
  const code = status === 401 ? "unauthorized" : status === 403 ? "forbidden" : status === 503 ? "unavailable" : "internal_error";
  return json({ code }, status);
}
