import assert from "node:assert/strict";
import test from "node:test";
import {
  callProbeBackend,
  isAllowedGithubUserId,
  OWNER_GITHUB_ID,
  probeInputSchema,
  PROBE_BACKEND_URL,
  syntheticNote,
} from "../src/probe.mjs";

test("only the configured numeric GitHub owner is allowed", () => {
  assert.equal(isAllowedGithubUserId(OWNER_GITHUB_ID), true);
  assert.equal(isAllowedGithubUserId(String(OWNER_GITHUB_ID)), false);
  assert.equal(isAllowedGithubUserId(OWNER_GITHUB_ID + 1), false);
});

test("nonce input is strict, bounded, and rejects a final newline", () => {
  assert.equal(probeInputSchema.safeParse({ nonce: "ABC123" }).success, true);
  assert.equal(probeInputSchema.safeParse({ nonce: "A".repeat(32) }).success, true);

  for (const input of [
    { nonce: "A".repeat(5) },
    { nonce: "A".repeat(33) },
    { nonce: "lower-1" },
    { nonce: "ABC123\n" },
    { nonce: "ABC 123" },
    { nonce: "日本語123" },
    { nonce: "ABC123", markdown: "private text" },
  ]) {
    assert.equal(probeInputSchema.safeParse(input).success, false);
  }
});

test("wrong owner is rejected before any backend request", async () => {
  let reachedBackend = false;
  await assert.rejects(
    callProbeBackend(
      "read",
      { githubUserId: OWNER_GITHUB_ID + 1, accessToken: "secret-token" },
      "VALID-1",
      async () => {
        reachedBackend = true;
        return Response.json({});
      },
    ),
    /許可されていません/,
  );
  assert.equal(reachedBackend, false);
});

test("save and read forward only the bounded action and nonce to the fixed backend", async () => {
  for (const action of ["save", "read"]) {
    const nonce = "VALID-1";
    const token = "github-token-never-returned";
    let forwardedUrl = "";
    let forwardedAuthorization = "";
    let forwardedBody;
    const result = await callProbeBackend(
      action,
      { githubUserId: OWNER_GITHUB_ID, accessToken: token },
      nonce,
      async (input, init) => {
        forwardedUrl = input;
        forwardedAuthorization = new Headers(init.headers).get("authorization") ?? "";
        forwardedBody = JSON.parse(String(init.body));
        return Response.json({
          nonce,
          found: true,
          record: {
            id: "mcp-probe-" + nonce,
            revision: 1,
            markdown: syntheticNote(nonce),
            unexpected: "not returned",
          },
        });
      },
    );

    assert.equal(forwardedUrl, PROBE_BACKEND_URL);
    assert.equal(forwardedAuthorization, "Bearer " + token);
    assert.deepEqual(forwardedBody, { action, nonce });
    assert.deepEqual(result, {
      nonce,
      found: true,
      record: {
        id: "mcp-probe-" + nonce,
        revision: 1,
        markdown: syntheticNote(nonce),
      },
    });
    assert.equal(JSON.stringify(result).includes(token), false);
  }
});

test("backend errors and unexpected records return generic failures", async () => {
  await assert.rejects(
    callProbeBackend(
      "save",
      { githubUserId: OWNER_GITHUB_ID, accessToken: "secret-token" },
      "VALID-1",
      async () => Response.json({ error: "secret-token" }, { status: 503 }),
    ),
    /利用できません/,
  );
  await assert.rejects(
    callProbeBackend(
      "read",
      { githubUserId: OWNER_GITHUB_ID, accessToken: "secret-token" },
      "VALID-1",
      async () => Response.json({
        nonce: "VALID-1",
        found: true,
        record: { id: "mcp-probe-VALID-1", revision: 1, markdown: "arbitrary input" },
      }),
    ),
    /応答を確認できません/,
  );
});
