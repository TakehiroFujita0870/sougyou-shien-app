import type { ConsentDescription } from "@cloudflare/workers-oauth-provider";
import type { McpMode } from "./mcp-mode.mjs";

export function renderMcpConsentPage(details: ConsentDescription, handle: string, mode: McpMode): string;
