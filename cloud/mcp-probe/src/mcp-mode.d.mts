export type McpMode = "founder-graph-v1" | "synthetic-probe-v1";

export const FOUNDER_GRAPH_MCP_MODE: "founder-graph-v1";
export const SYNTHETIC_PROBE_MCP_MODE: "synthetic-probe-v1";
export const MCP_AUDIENCE_VERSION: 1;
export const ACCESS_TOKEN_TTL_SECONDS: 3600;
export const FOUNDER_GRAPH_REFRESH_TOKEN_TTL_SECONDS: 2592000;

export function resolveMcpMode(value: string | undefined): McpMode | null;
export function oauthTokenLifetimes(modeValue: string | undefined): {
  accessTokenTTL: 3600;
  refreshTokenTTL: 0 | 2592000;
};
export function hasModeBoundGrant(props: unknown, mode: McpMode): boolean;
export function isLegacySyntheticGrant(props: unknown): boolean;
