import { env } from "cloudflare:workers";
import OAuthProvider, {
  AuthorizationError,
  authorizationErrorRedirect,
  type ConsentDescription,
  type OAuthHelpers,
} from "@cloudflare/workers-oauth-provider";
import { McpServer } from "@modelcontextprotocol/server";
import { createMcpHandler, getMcpAuthContext } from "agents/mcp/server";
import { safeAuthReason } from "./auth-diagnostics.mjs";
import {
  callProbeBackend,
  isAllowedGithubUserId,
  probeInputSchema,
  type ProbeAuthProps,
} from "./probe.mjs";
import { createBrowserRoutes, createPkcePair, hasReservedBrowserRedirect } from "./browser-routes.mjs";

const GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize";
const GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token";
const GITHUB_USER_URL = "https://api.github.com/user";

function createServer() {
  const server = new McpServer({ name: "Nebula架空データ接続試験", version: "0.1.0" });
  const props = getMcpAuthContext()?.props as ProbeAuthProps | undefined;

  if (!props || !isAllowedGithubUserId(props.githubUserId)) return server;

  server.registerTool(
    "save_probe_record",
    {
      description: "指定した試験用識別子に対応する固定の架空メモを保存します。本文は入力できません。",
      inputSchema: probeInputSchema,
      annotations: {
        readOnlyHint: false,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: false,
      },
    },
    async ({ nonce }) => ({
      content: [
        {
          type: "text",
          text: JSON.stringify(await callProbeBackend("save", props, nonce)),
        },
      ],
    }),
  );

  server.registerTool(
    "read_probe_record",
    {
      description: "指定した試験用識別子に対応する固定の架空メモを読み取ります。",
      inputSchema: probeInputSchema,
      annotations: {
        readOnlyHint: true,
        destructiveHint: false,
        idempotentHint: true,
        openWorldHint: false,
      },
    },
    async ({ nonce }) => ({
      content: [
        {
          type: "text",
          text: JSON.stringify(await callProbeBackend("read", props, nonce)),
        },
      ],
    }),
  );

  return server;
}

const mcpHandler = createMcpHandler(createServer);
const apiHandler = {
  fetch(request, bindings, context) {
    return mcpHandler(request, bindings, context);
  },
} satisfies ExportedHandler<Env>;

function escapeHtml(value: string): string {
  return value.replace(/[&<>"']/g, (character) => "&#" + character.charCodeAt(0) + ";");
}

function renderConsentPage(details: ConsentDescription, handle: string): string {
  const clientName = escapeHtml(details.clientName);
  const clientOrigin = details.clientDomain
    ? "公開元: <strong>" + escapeHtml(details.clientDomain) + "</strong>。"
    : "公開元を確認できないアプリです。";
  const scopeSummary = details.scope.length
    ? "許可する範囲: " + details.scope.map(escapeHtml).join(", ") + "。"
    : "この接続で使えるのは、固定した架空メモの保存と読取だけです。";
  const localWarning = details.redirectIsLoopback
    ? "<p><strong>この接続は、この端末上のアプリへ認証情報を返します。</strong>接続を始めたアプリの場合だけ続けてください。</p>"
    : "";

  return (
    "<!doctype html><html lang=\"ja\"><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">" +
    "<title>ChatGPT接続の確認</title><main><h1>ChatGPT接続を許可しますか？</h1>" +
    "<p><strong>" + clientName + "</strong>からの接続です。" + clientOrigin + " 認証情報は <strong>" +
    escapeHtml(details.redirectHost) + "</strong> へ返されます。</p>" +
    localWarning +
    "<p>" + scopeSummary + " GitHubの公開プロフィールだけを確認し、メールやリポジトリにはアクセスしません。</p>" +
    "<form method=\"post\" action=\"/authorize\"><input type=\"hidden\" name=\"handle\" value=\"" +
    escapeHtml(handle) + "\"><button name=\"decision\" value=\"approve\">許可してGitHubで確認</button> " +
    "<button name=\"decision\" value=\"deny\">許可しない</button></form></main></html>"
  );
}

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
  const oauth = oauthHelpers(bindings);
  const authRequest = await oauth.parseAuthRequest(request);
  const details = await oauth.describeConsent(authRequest);
  const consent = await oauth.beginConsent(authRequest);
  const browserConsent = await browserRoutes.renderConsent(authRequest.clientId, consent.handle);
  return htmlResponse(browserConsent ?? renderConsentPage(details, consent.handle), consent.headers);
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

  const approved = await oauth.approveConsent(request, handle);
  const browserClient = await browserRoutes.isBrowserClient(approved.request.clientId);
  const { verifier, challenge } = await createPkcePair();
  const { state, headers } = await oauth.beginUpstream(approved.request, {
    data: { verifier, channel: browserClient ? "browser" : "mcp" },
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
  const upstream = await oauth.finishUpstream<{ verifier: string; channel?: "browser" | "mcp" }>(request);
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
      metadata: { label: "Nebula synthetic probe" },
      scope: upstream.request.scope,
      props: { githubUserId, accessToken } satisfies ProbeAuthProps,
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
  accessTokenTTL: 3600,
  refreshTokenTTL: 0,
});
