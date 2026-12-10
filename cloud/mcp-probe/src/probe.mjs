import { z } from "zod";

export const OWNER_GITHUB_ID = 193402234;
export const PROBE_BACKEND_URL =
  "https://ldzinyehwmkadkivzcqh.supabase.co/functions/v1/nebula-mcp-probe";

export function isValidNonce(value) {
  if (typeof value !== "string") return false;
  const match = /^[A-Z0-9-]{6,32}$/.exec(value);
  return match !== null && match[0] === value;
}

export const probeInputSchema = z
  .object({
    nonce: z
      .string()
      .min(6)
      .max(32)
      .regex(/^[A-Z0-9-]{6,32}$/)
      .refine(isValidNonce, {
        message: "半角大文字・数字・ハイフンの6〜32文字で指定してください。",
      }),
  })
  .strict();

export function isAllowedGithubUserId(value) {
  return typeof value === "number" && value === OWNER_GITHUB_ID;
}

export function syntheticNote(nonce) {
  return "# Nebulaクラウド接続試験\n\n架空メモ " + nonce + "。実在の個人情報は含みません。";
}

export async function callProbeBackend(action, props, nonce, fetcher = fetch) {
  if (!isAllowedGithubUserId(props?.githubUserId)) {
    throw new Error("このGitHubアカウントは許可されていません。");
  }
  if (typeof props.accessToken !== "string" || props.accessToken.length === 0) {
    throw new Error("GitHub認証を確認できません。");
  }
  const parsed = probeInputSchema.safeParse({ nonce });
  if (!parsed.success) {
    throw new Error("試験用識別子は半角大文字・数字・ハイフンの6〜32文字で指定してください。");
  }

  let response;
  try {
    response = await fetcher(PROBE_BACKEND_URL, {
      method: "POST",
      headers: {
        Authorization: "Bearer " + props.accessToken,
        "Content-Type": "application/json",
      },
      body: JSON.stringify({ action, nonce }),
      redirect: "error",
      signal: AbortSignal.timeout(8000),
    });
  } catch {
    throw new Error("試験用バックエンドに接続できませんでした。");
  }
  if (!response.ok) throw new Error("試験用バックエンドは利用できません。");

  let payload;
  try {
    payload = await response.json();
  } catch {
    throw new Error("試験用バックエンドの応答を確認できません。");
  }
  if (!payload || typeof payload !== "object") {
    throw new Error("試験用バックエンドの応答を確認できません。");
  }
  const result = payload;
  if (result.nonce !== nonce) {
    throw new Error("試験用バックエンドの応答を確認できません。");
  }
  if (result.found === false) return { nonce, found: false };
  if (result.found !== true || !result.record || typeof result.record !== "object") {
    throw new Error("試験用バックエンドの応答を確認できません。");
  }

  const record = result.record;
  const expectedId = "mcp-probe-" + nonce;
  if (
    record.id !== expectedId ||
    record.markdown !== syntheticNote(nonce) ||
    record.revision !== 1
  ) {
    throw new Error("試験用バックエンドの応答を確認できません。");
  }

  return {
    nonce,
    found: true,
    record: {
      id: expectedId,
      revision: 1,
      markdown: syntheticNote(nonce),
    },
  };
}
