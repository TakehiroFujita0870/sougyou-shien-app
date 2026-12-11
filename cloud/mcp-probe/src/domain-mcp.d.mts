import type { McpServer } from "@modelcontextprotocol/server";

export interface DomainServiceBinding {
  fetch(request: Request): Promise<Response>;
}

export declare class DomainMcpError extends Error {
  readonly code: string;
}

export declare function createDomainServer(props: unknown, domainApi: DomainServiceBinding): Promise<McpServer>;
