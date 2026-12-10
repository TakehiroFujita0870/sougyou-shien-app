import type { OAuthHelpers } from "@cloudflare/workers-oauth-provider";

declare global {
  namespace Cloudflare {
    interface Env {
      OAUTH_KV: KVNamespace;
      OAUTH_PROVIDER: OAuthHelpers;
      MCP_RESOURCE: string;
      GITHUB_CALLBACK_URL: string;
      GITHUB_CLIENT_ID: string;
      GITHUB_CLIENT_SECRET: string;
    }
  }
  interface Env extends Cloudflare.Env {}
}

export {};
