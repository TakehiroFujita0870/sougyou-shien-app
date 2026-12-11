import assert from "node:assert/strict";
import test from "node:test";
import { InMemoryTransport, LATEST_PROTOCOL_VERSION } from "@modelcontextprotocol/server";
import { createDomainServer, DomainMcpError } from "../src/domain-mcp.mjs";
import { OWNER_GITHUB_ID } from "../src/probe.mjs";

const OWNER_HEADER = "owner-mvp";

function catalog() {
  return {
    read: [{
      name: "search",
      title: "Search",
      description: "Search safe graph projections.",
      readOnly: true,
      annotations: { readOnlyHint: true, destructiveHint: false, openWorldHint: false },
      inputSchema: {
        type: "object",
        required: ["query"],
        properties: { query: { type: "string", minLength: 1, maxLength: 100, description: "Search phrase" }, mode: { type: "string", enum: ["current", "all"], default: "current" } },
        additionalProperties: false,
      },
    }],
    write: [{
      name: "capture_idea",
      description: "Save one idea.",
      readOnly: false,
      annotations: { readOnlyHint: false, destructiveHint: true, openWorldHint: false },
      inputSchema: {
        type: "object",
        required: ["title"],
        properties: { title: { type: "string", minLength: 1 } },
        additionalProperties: false,
      },
      outputSchema: {
        type: "object",
        required: ["saved"],
        properties: { saved: { type: "boolean" } },
        additionalProperties: false,
      },
    }],
  };
}

function fakeBinding({ definitions = catalog(), callResponse, catalogResponse } = {}) {
  const calls = [];
  return {
    calls,
    async fetch(request) {
      const url = new URL(request.url);
      const entry = {
        method: request.method,
        pathname: url.pathname,
        headers: Object.fromEntries(request.headers),
        body: request.method === "POST" ? await request.json() : undefined,
      };
      calls.push(entry);
      if (url.pathname.endsWith("/mcp/tools")) {
        return catalogResponse ?? Response.json(definitions);
      }
      return callResponse ?? Response.json({ saved: true });
    },
  };
}

async function connect(server) {
  const [client, serverTransport] = InMemoryTransport.createLinkedPair();
  await server.connect(serverTransport);
  await client.start();
  let id = 0;
  const request = (method, params = {}) => new Promise((resolve, reject) => {
    const requestId = ++id;
    const timeout = setTimeout(() => reject(new Error("MCP request timed out")), 2_000);
    const previous = client.onmessage;
    client.onmessage = (message) => {
      if (message.id === requestId) {
        clearTimeout(timeout);
        client.onmessage = previous;
        resolve(message);
      } else previous?.(message);
    };
    client.send({ jsonrpc: "2.0", id: requestId, method, params }).catch(reject);
  });
  await request("initialize", {
    protocolVersion: LATEST_PROTOCOL_VERSION,
    capabilities: {},
    clientInfo: { name: "domain-mcp-test", version: "1" },
  });
  await client.send({ jsonrpc: "2.0", method: "notifications/initialized" });
  return {
    request,
    async close() {
      await server.close();
      await client.close();
    },
  };
}

test("owner-gated catalog registers JSON schemas and forwards calls through fixed routes", async () => {
  const binding = fakeBinding();
  const server = await createDomainServer({ githubUserId: OWNER_GITHUB_ID, accessToken: "must-not-forward" }, binding);
  const client = await connect(server);
  try {
    const listed = await client.request("tools/list");
    const tools = listed.result.tools;
    assert.deepEqual(tools.map((tool) => tool.name), ["search", "capture_idea"]);
    assert.deepEqual(tools[0].inputSchema.required, ["query"]);
    assert.equal(tools[0].annotations.readOnlyHint, true);
    assert.equal(tools[0].annotations.destructiveHint, false);
    assert.equal(tools[1].annotations.readOnlyHint, false);
    assert.equal(tools[1].annotations.destructiveHint, true);
    assert.deepEqual(tools[1].outputSchema.required, ["saved"]);
    const original = catalog();
    const definitions = [...original.read, ...original.write];
    for (let index = 0; index < tools.length; index += 1) {
      assert.deepEqual(tools[index].inputSchema, definitions[index].inputSchema);
      assert.deepEqual(tools[index].outputSchema, definitions[index].outputSchema);
      assert.equal(tools[index].description, definitions[index].description);
      assert.equal(tools[index].title, definitions[index].title);
      assert.deepEqual(tools[index].annotations, definitions[index].annotations);
    }

    const invalidCalls = [
      ["search", { query: 1 }],
      ["search", {}],
      ["search", { query: "safe", extra: true }],
      ["capture_idea", { title: 3 }],
    ];
    for (const [name, arguments_] of invalidCalls) {
      const response = await client.request("tools/call", { name, arguments: arguments_ });
      assert.equal(response.result.isError, true);
      assert.match(response.result.content[0].text, /Input validation error/);
    }
    assert.equal(binding.calls.length, 1, "invalid input must not reach the private Worker");

    const read = await client.request("tools/call", { name: "search", arguments: { query: "safe" } });
    const write = await client.request("tools/call", { name: "capture_idea", arguments: { title: "safe" } });
    assert.deepEqual(read.result.structuredContent, { saved: true });
    assert.deepEqual(write.result.structuredContent, { saved: true });
    assert.deepEqual(binding.calls.slice(1).map(({ method, pathname, body }) => ({ method, pathname, body })), [
      { method: "POST", pathname: "/v1/founder-graph/mcp/read/search", body: { query: "safe" } },
      { method: "POST", pathname: "/v1/founder-graph/mcp/write/capture_idea", body: { title: "safe" } },
    ]);
    assert.ok(binding.calls.every((call) => call.headers["x-local-owner-id"] === OWNER_HEADER));
    assert.ok(binding.calls.every((call) => !("cookie" in call.headers) && !("authorization" in call.headers)));
    assert.ok(binding.calls.every((call) => !JSON.stringify(call).includes("must-not-forward")));
    assert.ok(binding.calls.every((call) => !call.pathname.startsWith("/home") && !call.pathname.startsWith("/graph")));
  } finally {
    await client.close();
  }
});

test("wrong owner receives an empty server without any private Worker request", async () => {
  const binding = fakeBinding();
  const server = await createDomainServer({ githubUserId: OWNER_GITHUB_ID + 1 }, binding);
  const client = await connect(server);
  try {
    const response = await client.request("tools/list");
    assert.ok(response.error || response.result?.tools?.length === 0);
    assert.equal(binding.calls.length, 0);
  } finally {
    await client.close();
  }
});

test("duplicate names, unsafe paths, unknown schemas, remote refs and oversized catalogs fail closed", async () => {
  const duplicate = catalog();
  duplicate.write[0].name = duplicate.read[0].name;
  const unsafePath = catalog();
  unsafePath.read[0].name = "search/other";
  const unknownSchema = catalog();
  unknownSchema.read[0].inputSchema.unknownKeyword = true;
  const remoteReference = catalog();
  remoteReference.read[0].inputSchema.properties.query.$ref = "https://schema.invalid/query";
  const oversized = new Response(" ".repeat(1_048_577), { headers: { "content-type": "application/json" } });
  const booleanOutput = catalog();
  booleanOutput.write[0].outputSchema = true;
  const scalarOutput = catalog();
  scalarOutput.write[0].outputSchema = { type: "string" };
  const invalidTitle = catalog();
  invalidTitle.read[0].title = 42;
  const wrongGroup = catalog();
  wrongGroup.read[0].annotations.readOnlyHint = false;
  wrongGroup.read[0].readOnly = false;
  const cases = [
    [duplicate, undefined],
    [unsafePath, undefined],
    [unknownSchema, undefined],
    [remoteReference, undefined],
    [undefined, oversized],
    [booleanOutput, undefined],
    [scalarOutput, undefined],
    [invalidTitle, undefined],
    [wrongGroup, undefined],
  ];
  for (const [definitions, catalogResponse] of cases) {
    const binding = fakeBinding({ definitions, catalogResponse });
    await assert.rejects(
      createDomainServer({ githubUserId: OWNER_GITHUB_ID }, binding),
      (error) => error instanceof DomainMcpError && error.code === "invalid_catalog",
    );
  }
});

test("private Worker failures return a fixed safe MCP error without echoing details", async () => {
  const binding = fakeBinding({ callResponse: new Response("private backend detail", { status: 503 }) });
  const server = await createDomainServer({ githubUserId: OWNER_GITHUB_ID }, binding);
  const client = await connect(server);
  try {
    const response = await client.request("tools/call", { name: "search", arguments: { query: "safe" } });
    assert.equal(response.result.isError, true);
    assert.equal(response.result.content[0].text, JSON.stringify({ code: "domain_unavailable" }));
    assert.doesNotMatch(response.result.content[0].text, /private backend detail/);
  } finally {
    await client.close();
  }
});
