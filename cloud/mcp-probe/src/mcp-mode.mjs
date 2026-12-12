export const FOUNDER_GRAPH_MCP_MODE = "founder-graph-v1";
export const SYNTHETIC_PROBE_MCP_MODE = "synthetic-probe-v1";
export const MCP_AUDIENCE_VERSION = 1;
export const ACCESS_TOKEN_TTL_SECONDS = 60 * 60;
export const FOUNDER_GRAPH_REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 60 * 60;

export function resolveMcpMode(value) {
  if (value === undefined) return SYNTHETIC_PROBE_MCP_MODE;
  if (value === FOUNDER_GRAPH_MCP_MODE) return FOUNDER_GRAPH_MCP_MODE;
  return null;
}

export function oauthTokenLifetimes(modeValue) {
  const mode = resolveMcpMode(modeValue);
  return {
    accessTokenTTL: ACCESS_TOKEN_TTL_SECONDS,
    refreshTokenTTL: mode === FOUNDER_GRAPH_MCP_MODE ? FOUNDER_GRAPH_REFRESH_TOKEN_TTL_SECONDS : 0,
  };
}

export function hasModeBoundGrant(props, mode) {
  return props?.mode === mode && props?.audienceVersion === MCP_AUDIENCE_VERSION;
}

export function isLegacySyntheticGrant(props) {
  return props?.mode === undefined && props?.audienceVersion === undefined;
}
