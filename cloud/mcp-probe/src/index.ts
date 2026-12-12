import { env } from "cloudflare:workers";
import OAuthProvider, {
  AuthorizationError,
  authorizationErrorRedirect,
  type OAuthHelpers,
} from "@cloudflare/workers-oauth-provider";
import { createMcpHandler, getMcpAuthContext } from "agents/mcp/server";
import { safeAuthReason } from "./auth-diagnostics.mjs";
import {
  isAllowedGithubUserId,
  type ProbeAuthProps,
} from "./probe.mjs";
import { createMcpServerForRequest } from "./mcp-server.mjs";
import { renderMcpConsentPage } from "./oauth-consent.mjs";
import {
  MCP_AUDIENCE_VERSION,
  FOUNDER_GRAPH_MCP_MODE,
  SYNTHETIC_PROBE_MCP_MODE,
  oauthTokenLifetimes,
  resolveMcpMode,
  type McpMode,
} from "./mcp-mode.mjs";
import { createBrowserRoutes, createPkcePair, hasReservedBrowserRedirect } from "./browser-routes.mjs";

const GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize";
const GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token";
const GITHUB_USER_URL = "https://api.github.com/user";

async function createServer() {
  const props = getMcpAuthContext()?.props as ProbeAuthProps | undefined;
  return createMcpServerForRequest(env, props);
}

const mcpHandler = createMcpHandler(createServer);
const apiHandler = {
  fetch(request, bindings, context) {
    return mcpHandler(request, bindings, context);
  },
} satisfies ExportedHandler<Env>;

function textResponse(message: string, status: number, headers?: Headers): Response {
  const responseHeaders = new Headers(headers);
  responseHeaders.set("Content-Type", "text/plain; charset=utf-8");
  responseHeaders.set("Cache-Control", "no-store");
  return new Response(message, { status, headers: responseHeaders });
}

function htmlResponse(html: string, headers: Headers): Response {
  headers.set("Content-Type", "text/html; charset=utf-8");
  headers.set("Cache-Control", "no-store");
  headers.set(
    "Content-Security-Policy",
    "default-src 'none'; base-uri 'none'; frame-ancestors 'none'",
  );
  headers.set("X-Frame-Options", "DENY");
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("Referrer-Policy", "no-referrer");
  return new Response(html, { headers });
}

function oauthHelpers(bindings: Env): OAuthHelpers {
  return bindings.OAUTH_PROVIDER;
}

async function showConsent(request: Request, bindings: Env, browserRoutes: ReturnType<typeof createBrowserRoutes>): Promise<Response> {
  const mode = resolveMcpMode(bindings.NEBULA_MCP_MODE);
  if (!mode) return textResponse("接続設定を確認できませんでした。時間をおいて接続し直してください。", 503);
  const oauth = oauthHelpers(bindings);
  const authRequest = await oauth.parseAuthRequest(request);
  const details = await oauth.describeConsent(authRequest);
  const consent = await oauth.beginConsent(authRequest);
  const browserConsent = await browserRoutes.renderConsent(authRequest.clientId, consent.handle);
  return htmlResponse(browserConsent ?? renderMcpConsentPage(details, consent.handle, mode), consent.headers);
}

async function authorizeGithub(request: Request, bindings: Env, browserRoutes: ReturnType<typeof createBrowserRoutes>): Promise<Response> {
  const oauth = oauthHelpers(bindings);
  const form = await request.formData();
  const handle = form.get("handle");
  if (typeof handle !== "string" || handle.length === 0) {
    return textResponse("この認証画面は期限切れです。接続をやり直してください。", 400);
  }

  if (form.get("decision") !== "approve") {
    const denied = await oauth.denyConsent(request, handle);
    denied.headers.set("Cache-Control", "no-store");
    return new Response(null, { status: 302, headers: denied.headers });
  }

  const mode = resolveMcpMode(bindings.NEBULA_MCP_MODE);
  if (!mode) return textResponse("接続設定を確認できませんでした。時間をおいて接続し直してください。", 503);

  const approved = await oauth.approveConsent(request, handle);
  const browserClient = await browserRoutes.isBrowserClient(approved.request.clientId);
  const { verifier, challenge } = await createPkcePair();
  const { state, headers } = await oauth.beginUpstream(approved.request, {
    data: { verifier, channel: browserClient ? "browser" : "mcp", mode, audienceVersion: MCP_AUDIENCE_VERSION },
    headers: approved.headers,
  });
  const target = new URL(GITHUB_AUTHORIZE_URL);
  target.searchParams.set("client_id", bindings.GITHUB_CLIENT_ID);
  target.searchParams.set("redirect_uri", bindings.GITHUB_CALLBACK_URL);
  target.searchParams.set("state", state);
  target.searchParams.set("code_challenge", challenge);
  target.searchParams.set("code_challenge_method", "S256");
  target.searchParams.set("allow_signup", "false");
  // Deliberately omit GitHub's scope parameter: the MCP probe needs public profile access only.
  headers.set("Location", target.href);
  headers.set("Cache-Control", "no-store");
  return new Response(null, { status: 302, headers });
}

async function exchangeGithubCode(
  request: Request,
  bindings: Env,
  code: string,
  verifier: string,
): Promise<string> {
  if (typeof verifier !== 'string' || !verifier) throw new Error('exchange_missing_verifier');
  let response: Response;
  try { response = await fetch(GITHUB_TOKEN_URL, {
    method: "POST",
    headers: { Accept: "application/json", "Content-Type": "application/json" },
    body: JSON.stringify({
      client_id: bindings.GITHUB_CLIENT_ID,
      client_secret: bindings.GITHUB_CLIENT_SECRET,
      code,
      redirect_uri: bindings.GITHUB_CALLBACK_URL,
      code_verifier: verifier,
    }),
    redirect: "error",
    signal: AbortSignal.timeout(8000),
  }); } catch { throw new Error('exchange_transport_failure'); }
  if (!response.ok) throw new Error(`exchange_http_${response.status}`);
  let payload: unknown;
  try { payload = await response.json(); } catch { throw new Error('exchange_invalid_json'); }
  if (!payload || typeof payload !== "object") throw new Error("exchange_invalid_payload");
  if (typeof (payload as Record<string, unknown>).error === "string") {
    const reason = safeAuthReason(`exchange_${(payload as Record<string, unknown>).error}`);
    throw new Error(reason === 'unexpected' ? 'exchange_provider_error' : reason);
  }
  const accessToken = (payload as Record<string, unknown>).access_token;
  if (typeof accessToken !== "string" || accessToken.length === 0) {
    throw new Error("exchange_missing_token");
  }
  return accessToken;
}

async function finishGithubLogin(request: Request, bindings: Env, browserRoutes: ReturnType<typeof createBrowserRoutes>): Promise<Response> {
  const oauth = oauthHelpers(bindings);
  const upstream = await oauth.finishUpstream<{
    verifier: string;
    channel?: "browser" | "mcp";
    mode: McpMode;
    audienceVersion: number;
  }>(request);
  const configuredMode = resolveMcpMode(bindings.NEBULA_MCP_MODE);
  if (!configuredMode) return textResponse("接続設定を確認できませんでした。時間をおいて接続し直してください。", 503, upstream.headers);
  if (upstream.data.mode !== configuredMode || upstream.data.audienceVersion !== MCP_AUDIENCE_VERSION) {
    upstream.headers.set("Location", authorizationErrorRedirect(upstream.request, "access_denied"));
    upstream.headers.set("Cache-Control", "no-store");
    return new Response(null, { status: 302, headers: upstream.headers });
  }
  const callback = new URL(request.url);
  const code = callback.searchParams.get("code");

  if (callback.searchParams.has("error") || !code) {
    upstream.headers.set(
      "Location",
      authorizationErrorRedirect(upstream.request, "access_denied"),
    );
    upstream.headers.set("Cache-Control", "no-store");
    return new Response(null, { status: 302, headers: upstream.headers });
  }

  let stage = "github_exchange";
  try {
    const accessToken = await exchangeGithubCode(request, bindings, code, upstream.data.verifier);
    stage = "github_profile";
    const profile = await fetch(GITHUB_USER_URL, {
      headers: {
        Authorization: "Bearer " + accessToken,
        Accept: "application/vnd.github+json",
        "User-Agent": "Nebula-Synthetic-Probe",
        "X-GitHub-Api-Version": "2022-11-28",
      },
      redirect: "error",
      signal: AbortSignal.timeout(8000),
    });
    if (!profile.ok) throw new Error("GitHub profile check failed.");
    const user: unknown = await profile.json();
    const githubUserId =
      user && typeof user === "object" ? (user as Record<string, unknown>).id : undefined;
    if (!isAllowedGithubUserId(githubUserId)) {
      upstream.headers.set(
        "Location",
        authorizationErrorRedirect(upstream.request, "access_denied", "This GitHub account is not permitted."),
      );
      upstream.headers.set("Cache-Control", "no-store");
      return new Response(null, { status: 302, headers: upstream.headers });
    }

    if (upstream.data.channel === "browser") {
      stage = "browser_session";
      const browserResponse = await browserRoutes.completeBrowserLogin(request, githubUserId, upstream);
      if (browserResponse) return browserResponse;
      throw new Error("browser_session_unavailable");
    }

    stage = "mcp_grant";
    const { redirectTo } = await oauth.completeAuthorization({
      request: upstream.request,
      userId: String(githubUserId),
      metadata: { label: upstream.data.mode === FOUNDER_GRAPH_MCP_MODE ? "Nebula" : "Nebula synthetic probe" },
      scope: upstream.request.scope,
      props: {
        githubUserId,
        mode: upstream.data.mode,
        audienceVersion: upstream.data.audienceVersion,
        ...(upstream.data.mode === SYNTHETIC_PROBE_MCP_MODE ? { accessToken } : {}),
      } satisfies ProbeAuthProps,
    });
    upstream.headers.set("Location", redirectTo);
    upstream.headers.set("Cache-Control", "no-store");
    return new Response(null, { status: 302, headers: upstream.headers });
  } catch (error) {
    const reason = safeAuthReason(error instanceof Error ? error.message : undefined);
    return textResponse(`接続を完了できませんでした。確認コード: ${stage}/${reason}`, 502, upstream.headers);
  }
}

const defaultHandler = {
  async fetch(request, bindings) {
    const url = new URL(request.url);
    if (url.pathname === "/health" && request.method === "GET") {
      return Response.json({ status: "ok" }, { headers: { "Cache-Control": "no-store" } });
    }

    try {
      const browserRoutes = createBrowserRoutes(bindings);
      const browserResponse = await browserRoutes.fetch(request);
      if (browserResponse) return browserResponse;
      if (url.pathname === "/authorize" && request.method === "GET") {
        return await showConsent(request, bindings, browserRoutes);
      }
      if (url.pathname === "/authorize" && request.method === "POST") {
        return await authorizeGithub(request, bindings, browserRoutes);
      }
      if (url.pathname === "/callback" && request.method === "GET") {
        return await finishGithubLogin(request, bindings, browserRoutes);
      }
      if (url.pathname === "/authorize" || url.pathname === "/callback") {
        return textResponse("この操作には対応していません。", 405);
      }
      return textResponse("ページが見つかりません。", 404);
    } catch (error) {
      if (error instanceof AuthorizationError) {
        if (error.redirectTo) return Response.redirect(error.redirectTo, 302);
        return textResponse("認証要求を確認できませんでした。接続をやり直してください。", 400);
      }
      return textResponse("認証を完了できませんでした。時間をおいて接続をやり直してください。", 500);
    }
  },
} satisfies ExportedHandler<Env>;

export default new OAuthProvider<Env>({
  apiHandler,
  apiRoute: "/mcp",
  authorizeEndpoint: "/authorize",
  clientRegistrationEndpoint: "/register",
  defaultHandler,
  tokenEndpoint: "/token",
  clientRegistrationCallback: ({ clientMetadata }) => hasReservedBrowserRedirect(clientMetadata, env.BROWSER_APP_ORIGIN)
    ? { code: "invalid_client_metadata", description: "This redirect URI is reserved." }
    : undefined,
  resourceMetadata: { resource: env.MCP_RESOURCE },
  ...oauthTokenLifetimes(env.NEBULA_MCP_MODE),
});
