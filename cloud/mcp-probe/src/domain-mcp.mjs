import { fromJsonSchema, McpServer } from "@modelcontextprotocol/server";
import { isAllowedGithubUserId } from "./probe.mjs";

const DOMAIN_BASE = "https://nebula-domain-api";
const OWNER_HEADER = "owner-mvp";
const MAX_PAYLOAD_BYTES = 1_048_576;
const DOMAIN_REQUEST_TIMEOUT_MS = 60_000;
const TOOL_HTTP_ERROR_CODES = new Map([
  [400, "invalid_request"],
  [403, "forbidden"],
  [404, "not_found"],
  [409, "conflict"],
  [429, "rate_limited"],
]);
const TOOL_NAME = /^[a-z][a-z0-9_]{0,99}$/;
const DEFINITION_KEYS = new Set(["name", "title", "description", "readOnly", "annotations", "inputSchema", "outputSchema"]);
const ANNOTATION_KEYS = new Set(["readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"]);
const SCHEMA_KEYS = new Set([
  "title", "description", "default", "deprecated", "readOnly", "writeOnly", "examples", "format",
  "type", "enum", "const", "multipleOf", "maximum", "exclusiveMaximum", "minimum", "exclusiveMinimum",
  "maxLength", "minLength", "pattern", "maxItems", "minItems", "uniqueItems", "maxContains", "minContains",
  "maxProperties", "minProperties", "required", "dependentRequired", "allOf", "anyOf", "oneOf", "not", "if",
  "then", "else", "properties", "patternProperties", "additionalProperties", "propertyNames", "dependentSchemas",
  "items", "prefixItems", "contains", "unevaluatedItems", "unevaluatedProperties", "contentEncoding",
  "contentMediaType", "contentSchema", "$defs",
]);
const MAP_SCHEMA_KEYS = new Set(["properties", "patternProperties", "dependentSchemas", "$defs"]);
const ARRAY_SCHEMA_KEYS = new Set(["allOf", "anyOf", "oneOf", "prefixItems"]);
const SINGLE_SCHEMA_KEYS = new Set([
  "not", "if", "then", "else", "additionalProperties", "propertyNames", "items", "contains",
  "unevaluatedItems", "unevaluatedProperties", "contentSchema",
]);

export class DomainMcpError extends Error {
  constructor(code) {
    super(code);
    this.name = "DomainMcpError";
    this.code = code;
  }
}

function fail(code = "invalid_catalog") {
  throw new DomainMcpError(code);
}

function isRecord(value) {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return false;
  const prototype = Object.getPrototypeOf(value);
  return prototype === Object.prototype || prototype === null;
}

async function readJsonLimited(response) {
  const contentType = response.headers.get("content-type") ?? "";
  if (!/^application\/json(?:\s*;|$)/i.test(contentType)) fail();
  const contentLength = Number(response.headers.get("content-length"));
  if (Number.isFinite(contentLength) && contentLength > MAX_PAYLOAD_BYTES) fail();
  const reader = response.body?.getReader();
  if (!reader) fail();
  const chunks = [];
  let size = 0;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_PAYLOAD_BYTES) {
      await reader.cancel().catch(() => {});
      fail();
    }
    chunks.push(value);
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  try { return JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(bytes)); }
  catch { fail(); }
}

function validateSchemaTree(schema, state, depth = 0) {
  if (typeof schema === "boolean") return;
  if (!isRecord(schema) || depth > 32 || ++state.nodes > 20_000) fail();
  for (const [key, value] of Object.entries(schema)) {
    if (key === "$ref" || key === "$dynamicRef" || key === "$id" || key === "$schema" || !SCHEMA_KEYS.has(key)) fail();
    if (MAP_SCHEMA_KEYS.has(key)) {
      if (!isRecord(value)) fail();
      for (const child of Object.values(value)) validateSchemaTree(child, state, depth + 1);
    } else if (ARRAY_SCHEMA_KEYS.has(key)) {
      if (!Array.isArray(value)) fail();
      for (const child of value) validateSchemaTree(child, state, depth + 1);
    } else if (SINGLE_SCHEMA_KEYS.has(key)) validateSchemaTree(value, state, depth + 1);
  }
}

function prepareDefinition(definition, group, names, schemaState) {
  if (!isRecord(definition) || Object.keys(definition).some((key) => !DEFINITION_KEYS.has(key))) fail();
  if (typeof definition.name !== "string" || !TOOL_NAME.test(definition.name) || names.has(definition.name)) fail();
  if (typeof definition.description !== "string" || definition.description.length > 8_000) fail();
  if (definition.title !== undefined && (typeof definition.title !== "string" || definition.title.length > 200)) fail();
  if (!isRecord(definition.inputSchema) || definition.inputSchema.type !== "object") fail();
  if (definition.outputSchema !== undefined && (!isRecord(definition.outputSchema) || definition.outputSchema.type !== "object")) fail();
  const annotations = definition.annotations;
  if (!isRecord(annotations) || Object.keys(annotations).some((key) => !ANNOTATION_KEYS.has(key))) fail();
  for (const key of ["readOnlyHint", "destructiveHint", "openWorldHint", ...(annotations.idempotentHint === undefined ? [] : ["idempotentHint"])]) {
    if (typeof annotations[key] !== "boolean") fail();
  }
  if (annotations.readOnlyHint && annotations.destructiveHint) fail();
  if ((group === "read") !== annotations.readOnlyHint) fail();
  if (definition.readOnly !== undefined && definition.readOnly !== annotations.readOnlyHint) fail();
  validateSchemaTree(definition.inputSchema, schemaState);
  if (definition.outputSchema !== undefined) validateSchemaTree(definition.outputSchema, schemaState);
  let inputSchema;
  let outputSchema;
  try {
    inputSchema = fromJsonSchema(definition.inputSchema);
    if (definition.outputSchema !== undefined) outputSchema = fromJsonSchema(definition.outputSchema);
  } catch { fail(); }
  names.add(definition.name);
  return { ...definition, group, inputSchema, outputSchema, annotations: { ...annotations } };
}

function prepareCatalog(value) {
  if (!isRecord(value) || Object.keys(value).length !== 2 || !Array.isArray(value.read) || !Array.isArray(value.write)) fail();
  const names = new Set();
  const schemaState = { nodes: 0 };
  return [
    ...value.read.map((definition) => prepareDefinition(definition, "read", names, schemaState)),
    ...value.write.map((definition) => prepareDefinition(definition, "write", names, schemaState)),
  ];
}

async function requestJson(domainApi, path, { method = "GET", body, invalidCode = "invalid_response" } = {}) {
  let response;
  try {
    response = await domainApi.fetch(new Request(`${DOMAIN_BASE}${path}`, {
      method,
      headers: {
        accept: "application/json",
        "x-local-owner-id": OWNER_HEADER,
        ...(body === undefined ? {} : { "content-type": "application/json" }),
      },
      ...(body === undefined ? {} : { body: JSON.stringify(body) }),
      redirect: "error",
      signal: AbortSignal.timeout(DOMAIN_REQUEST_TIMEOUT_MS),
    }));
  } catch { fail("domain_unavailable"); }
  if (!response.ok) {
    fail(method === "POST" ? (TOOL_HTTP_ERROR_CODES.get(response.status) ?? "domain_unavailable") : "domain_unavailable");
  }
  let payload;
  try { payload = await readJsonLimited(response); }
  catch { fail(invalidCode); }
  if (!isRecord(payload)) fail(invalidCode);
  return payload;
}

function toolError(code) {
  return { isError: true, content: [{ type: "text", text: JSON.stringify({ code }) }] };
}

async function callDomainTool(domainApi, group, name, arguments_) {
  let result;
  try {
    result = await requestJson(domainApi, `/v1/founder-graph/mcp/${group}/${encodeURIComponent(name)}`, {
      method: "POST",
      body: arguments_,
    });
  } catch (error) {
    const allowedCode = new Set([
      "domain_unavailable", "invalid_response", "invalid_request", "forbidden", "not_found", "conflict", "rate_limited",
    ]);
    const code = error instanceof DomainMcpError && allowedCode.has(error.code) ? error.code : "domain_unavailable";
    return toolError(code);
  }
  return { content: [{ type: "text", text: JSON.stringify(result) }], structuredContent: result };
}

/**
 * Registers the private Python MCP catalog only for the fixed GitHub owner.
 * Read results stay behind Python's shareable domain projection; this module never
 * calls the UI /home or /graph projections and does not build a raw-record path.
 */
export async function createDomainServer(props, domainApi) {
  const server = new McpServer({ name: "Nebula Founder Graph", version: "1.0.0" });
  if (!isAllowedGithubUserId(props?.githubUserId)) return server;
  if (!domainApi || typeof domainApi.fetch !== "function") fail("domain_unavailable");
  const catalogResponse = await requestJson(domainApi, "/v1/founder-graph/mcp/tools", { invalidCode: "invalid_catalog" });
  const definitions = prepareCatalog(catalogResponse);
  for (const definition of definitions) {
    const { name, title, description, annotations, inputSchema, outputSchema, group } = definition;
    server.registerTool(name, {
      ...(title === undefined ? {} : { title }),
      description,
      inputSchema,
      ...(outputSchema === undefined ? {} : { outputSchema }),
      annotations,
    }, (arguments_) => callDomainTool(domainApi, group, name, arguments_));
  }
  return server;
}
