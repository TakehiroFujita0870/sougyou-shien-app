# Nebula MCP probe Worker

This Worker exposes an OAuth-protected Streamable HTTP MCP endpoint at `/mcp`, plus a public `GET /health` response. The authenticated account must have GitHub numeric ID `193402234`. The only MCP tools are `save_probe_record` and `read_probe_record`; both accept only a 6–32 character ASCII nonce made of uppercase letters, digits, and hyphens.

The Worker sends only `{ action, nonce }` to the fixed Supabase Edge Function URL in `src/probe.ts`. The Edge Function chooses the stored Markdown itself. No arbitrary text, repository access, email access, or GitHub access token is returned to the MCP client. OAuth props holding the GitHub token are encrypted by `@cloudflare/workers-oauth-provider`; the MCP access token lasts one hour and refresh tokens are disabled, so the user may need to reconnect after expiry.

## GitHub OAuth settings

The production OAuth App callback URL is `https://nebula-mcp-spike.takehiro-mayu-photo-share.workers.dev/callback`. The login request deliberately omits GitHub's `scope` parameter, which leaves access limited to the public profile. Do not add `repo`, `user:email`, or `offline_access` scopes. The flow uses the provider's browser-bound consent and state helpers and GitHub PKCE.

Production secrets are `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET`. The current provider handles consent and upstream state without a separate cookie-encryption secret. Do not place secret values in this repository, command arguments, or logs.

## Free Cloudflare setup and deploy

Run dependency installation and checks from this directory in the WSL Ubuntu clone:

```sh
npm ci
npm test
npm run type-check
```

Deploy from Windows PowerShell using the existing Cloudflare login. This keeps the OAuth CLI credentials in the Windows profile; no login is needed in WSL:

```powershell
Set-Location -LiteralPath '\\wsl.localhost\Ubuntu\home\hp\projects\nebula-free-tier-spike\cloud\mcp-probe'
npx wrangler@4.169.0 secret put GITHUB_CLIENT_ID --config .\wrangler.jsonc
npx wrangler@4.169.0 secret put GITHUB_CLIENT_SECRET --config .\wrangler.jsonc
npx wrangler@4.169.0 deploy --config .\wrangler.jsonc
```

Wrangler prompts for each secret through standard input. Never place secret values in the command line, this repository, or logs. The `OAUTH_KV` binding is configured in `wrangler.jsonc` with the dedicated free KV namespace. The account ID is fixed in that config to prevent deploying into a different account. These commands deploy only `nebula-mcp-spike`; they do not change the existing Nebula Worker or application.

For local development, create `.dev.vars` from `.dev.vars.example` using a separate GitHub OAuth App whose callback is `http://localhost:8788/callback`, then run:

```sh
npm run dev
```

The committed configuration points at the production test namespace and URL. Local testing should use a separate namespace and the local values shown in `.dev.vars.example`.

## Checks

```sh
npm test
npm run type-check
```

These checks cover owner rejection, strict nonce bounds (including a trailing newline), fixed backend forwarding, and output sanitization. They do not prove the deployed GitHub OAuth flow or a real ChatGPT connection; those require the authorized end-to-end probe after deployment.
