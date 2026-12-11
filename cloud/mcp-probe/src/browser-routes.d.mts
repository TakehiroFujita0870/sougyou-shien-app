import type { OAuthHelpers, ResumedUpstream } from "@cloudflare/workers-oauth-provider";

export interface BrowserRouteBindings {
  OAUTH_KV: KVNamespace;
  OAUTH_PROVIDER: OAuthHelpers;
  BROWSER_APP_ORIGIN: string;
  DOMAIN_API: Fetcher;
  ASSETS: Fetcher;
}

export interface BrowserRoutes {
  fetch(request: Request): Promise<Response | null>;
  getBrowserClient(): Promise<{ clientId: string }>;
  isBrowserClient(clientId: string): Promise<boolean>;
  renderConsent(clientId: string, handle: string): Promise<string | null>;
  completeBrowserLogin(
    request: Request,
    githubUserId: number,
    upstream: ResumedUpstream<{ verifier: string; channel?: string }>,
  ): Promise<Response | null>;
}

export function hasReservedBrowserRedirect(metadata: Record<string, unknown>, expectedOrigin: string): boolean;
export function createPkcePair(cryptoImpl?: Crypto): Promise<{ verifier: string; challenge: string }>;
export function createBrowserRoutes(bindings: BrowserRouteBindings, options?: { now?: () => number; cryptoImpl?: Crypto }): BrowserRoutes;
