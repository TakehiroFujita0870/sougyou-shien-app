import type { McpServer } from "@modelcontextprotocol/server";
import type { ProbeAuthProps } from "./probe.mjs";

export function createMcpServerForRequest(
  bindings: Env,
  props: ProbeAuthProps | undefined,
): Promise<McpServer>;
