import { McpServer } from "@modelcontextprotocol/server";
import {
  callProbeBackend,
  isAllowedGithubUserId,
  probeInputSchema,
} from "./probe.mjs";
import { createDomainServer } from "./domain-mcp.mjs";
import {
  FOUNDER_GRAPH_MCP_MODE,
  SYNTHETIC_PROBE_MCP_MODE,
  hasModeBoundGrant,
  isLegacySyntheticGrant,
  resolveMcpMode,
} from "./mcp-mode.mjs";

function emptyServer(mode) {
  return new McpServer({
    name: mode === FOUNDER_GRAPH_MCP_MODE ? "Nebula Founder Graph" : "Nebula架空データ接続試験",
    version: "0.1.0",
  });
}

/** Create the per-request MCP server for the configured mode and OAuth grant. */
export async function createMcpServerForRequest(bindings, props) {
  const mode = resolveMcpMode(bindings?.NEBULA_MCP_MODE);
  const server = emptyServer(mode);
  if (!props || !isAllowedGithubUserId(props.githubUserId) || mode === null) return server;

  if (mode === FOUNDER_GRAPH_MCP_MODE) {
    if (!hasModeBoundGrant(props, FOUNDER_GRAPH_MCP_MODE)) return server;
    return createDomainServer(props, bindings.DOMAIN_API);
  }

  if (mode !== SYNTHETIC_PROBE_MCP_MODE) return server;
  const hasNewProbeGrant = hasModeBoundGrant(props, SYNTHETIC_PROBE_MCP_MODE);
  const hasExistingProbeGrant = isLegacySyntheticGrant(props);
  if ((!hasNewProbeGrant && !hasExistingProbeGrant)
    || typeof props.accessToken !== "string" || props.accessToken.length === 0) return server;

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
      content: [{ type: "text", text: JSON.stringify(await callProbeBackend("save", props, nonce)) }],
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
      content: [{ type: "text", text: JSON.stringify(await callProbeBackend("read", props, nonce)) }],
    }),
  );

  return server;
}
