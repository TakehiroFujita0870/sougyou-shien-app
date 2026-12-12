import type { z } from "zod";

export type ProbeAuthProps = {
  githubUserId: number;
  accessToken?: string;
  mode?: "founder-graph-v1" | "synthetic-probe-v1";
  audienceVersion?: number;
};

export type ProbeRecord = {
  id: string;
  revision: 1;
  markdown: string;
};

export type ProbeResult =
  | { nonce: string; found: false }
  | { nonce: string; found: true; record: ProbeRecord };

export const OWNER_GITHUB_ID: number;
export const PROBE_BACKEND_URL: string;
export const probeInputSchema: z.ZodObject<{ nonce: z.ZodString }>;
export function isValidNonce(value: unknown): value is string;
export function isAllowedGithubUserId(value: unknown): value is number;
export function syntheticNote(nonce: string): string;
export function callProbeBackend(
  action: "save" | "read",
  props: ProbeAuthProps & { accessToken: string },
  nonce: string,
  fetcher?: (input: string, init: RequestInit) => Promise<Response>,
): Promise<ProbeResult>;
