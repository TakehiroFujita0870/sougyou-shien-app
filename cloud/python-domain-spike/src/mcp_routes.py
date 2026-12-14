"""Bounded HTTP composition for the implemented private Founder Graph MCP tools."""
from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any
from urllib.parse import urlsplit

import database
from diagnostics import record_mcp_failure
from candidate_runtime import process_saved_brief
from index_runtime import process_index_queue
from admin_runtime import call_admin
from search_mcp_runtime import search_mcp
from asset_routes import (
    InvalidRequest,
    RouteResponse,
    _json_body,
    _owner_allowed,
    _safe_error,
    _validate_schema,
    request_method,
)
from nebula.founder_graph_mcp import McpReadError, McpReadSurface
from nebula.founder_graph_mcp_write import McpWriteSurface
from nebula.founder_graph_mcp_research import McpResearchCampaignSurface
from nebula.founder_graph_neo4j_codec import json_value
from nebula.founder_graph_postgres_asset_write import PostgresAssetWriteService
from nebula.founder_graph_postgres_brief_write import PostgresIdeaBriefStore, PostgresIdeaBriefWriteService
from nebula.founder_graph_postgres_brief_read import PostgresGraphBriefReadService
from nebula.founder_graph_postgres_capture_write import PostgresCaptureWriteService
from nebula.founder_graph_postgres_citation_write import PostgresCitationWriteService
from nebula.founder_graph_postgres_mcp_read import PostgresGraphReadPort
from nebula.founder_graph_postgres_search import PostgresGraphSearchPort
from nebula.graph_admin_mcp import definitions as graph_admin_definitions
from nebula.founder_graph_read import GraphReadError, GraphReadNotFoundError, GraphReadTimeoutError, GraphReadUnavailableError


_PREFIX = "/v1/founder-graph/mcp/"
MAX_MCP_HTTP_BODY_BYTES = 1024 * 1024
_READ_TOOLS = frozenset({"search", "fetch", "fetch_idea_brief"})
_WRITE_TOOLS = frozenset({"capture_asset", "capture_idea", "capture_source", "append_claim", "capture_evidence"})
_BRIEF_WRITE_TOOLS = frozenset({"save_idea_brief", "append_research_finding"})
_ADMIN_READ_TOOLS = frozenset({"audit_graph", "propose_graph_cleanup"})
_ADMIN_WRITE_TOOLS = frozenset({"apply_graph_cleanup"})


class _CatalogPort:
    owner_id = database.OWNER_ID


class _ReadComposition:
    """Join the independently validated fetch and brief readers on one cursor."""

    def __init__(self, fetcher: Any, brief_reader: Any, fetch_rows) -> None:
        self.owner_id = database.OWNER_ID
        self._fetcher = fetcher
        self._brief_reader = brief_reader
        self._fetch_rows = fetch_rows

    def fetch(self, node_id: str, *, owner_id: str):
        return self._fetcher.fetch(node_id, owner_id=owner_id)

    def fetch_mcp_target(self, node_id: str, *, owner_id: str):
        try:
            return self.fetch(node_id, owner_id=owner_id)
        except GraphReadNotFoundError:
            # The generic node reader deliberately hides assertions. Resolve
            # their proof in this same transaction before showing any metadata.
            proofs = PostgresGraphSearchPort(self._fetch_rows, owner_id=self.owner_id)
            return proofs.fetch_relation_assertion(node_id, owner_id=owner_id)

    def fetch_idea_brief(self, idea_id: str, *, owner_id: str):
        return self._brief_reader.fetch_idea_brief(idea_id, owner_id=owner_id)


class _WriteComposition:
    """Join only the implemented Postgres capture and citation operations."""

    def __init__(self, asset_writer: Any, capture_writer: Any, citation_writer: Any) -> None:
        self.owner_id = database.OWNER_ID
        self._asset_writer = asset_writer
        self._capture_writer = capture_writer
        self._citation_writer = citation_writer

    def put_node(self, node: Any, **kwargs: Any):
        if kwargs.get("operation") == "append_claim":
            return self._citation_writer.put_node(node, **kwargs)
        return self._asset_writer.put_node(node, **kwargs)

    def capture_idea(self, *args: Any, **kwargs: Any):
        return self._capture_writer.capture_idea(*args, **kwargs)

    def capture_source(self, *args: Any, **kwargs: Any):
        return self._capture_writer.capture_source(*args, **kwargs)

    def capture_evidence(self, *args: Any, **kwargs: Any):
        return self._citation_writer.capture_evidence(*args, **kwargs)


def _definitions() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    reads = McpReadSurface(_CatalogPort()).tool_definitions()
    writes = McpWriteSurface(_CatalogPort()).tool_definitions()
    # The canonical Brief definitions are exposed when a store is available.
    # This marker is catalog-only; request handling constructs the real store
    # inside its owner-bound write transaction.
    briefs = McpResearchCampaignSurface(_CatalogPort(), brief_store=_CatalogPort()).tool_definitions()
    read_tools = [json_value(item) for item in reads if item.get("name") in _READ_TOOLS]
    write_tools = [json_value(item) for item in writes if item.get("name") in _WRITE_TOOLS]
    brief_tools = [json_value(item) for item in briefs if item.get("name") in _BRIEF_WRITE_TOOLS]
    if (
        {item.get("name") for item in read_tools} != _READ_TOOLS
        or {item.get("name") for item in write_tools} != _WRITE_TOOLS
        or {item.get("name") for item in brief_tools} != _BRIEF_WRITE_TOOLS
    ):
        raise RuntimeError("MCP tool definitions are incomplete")
    write_tools.extend(brief_tools)
    admin = tuple(json_value(item) for item in graph_admin_definitions())
    if {item["name"] for item in admin} != _ADMIN_READ_TOOLS | _ADMIN_WRITE_TOOLS:
        raise RuntimeError("admin MCP tool definitions are incomplete")
    read_tools.extend(item for item in admin if item["name"] in _ADMIN_READ_TOOLS)
    write_tools.extend(item for item in admin if item["name"] in _ADMIN_WRITE_TOOLS)
    return read_tools, write_tools


def _fetch_rows(cursor: Any):
    def fetch(sql: str, params: Mapping[str, Any]):
        cursor.execute(sql, params)
        if cursor.description is None:
            return ()
        columns = [column[0] for column in cursor.description]
        return tuple(dict(zip(columns, row)) for row in cursor.fetchall())

    return fetch


def _http_bounded_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Apply the transport's 1 MiB default only where canonical schemas omit a string limit."""
    result = dict(schema)
    if result.get("type") == "string":
        result.setdefault("maxLength", MAX_MCP_HTTP_BODY_BYTES)
    if result.get("type") == "object":
        properties = result.get("properties")
        if isinstance(properties, Mapping):
            result["properties"] = {
                key: _http_bounded_schema(child) for key, child in properties.items()
            }
        additional = result.get("additionalProperties")
        if isinstance(additional, Mapping):
            result["additionalProperties"] = _http_bounded_schema(additional)
    if result.get("type") == "array" and isinstance(result.get("items"), Mapping):
        result["items"] = _http_bounded_schema(result["items"])
    return result


def _without_schema_composition(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Translate the canonical schema's const/union keywords for the HTTP validator."""
    result: dict[str, Any] = {}
    for key, value in schema.items():
        if key in {"const", "oneOf", "anyOf", "default", "uniqueItems"}:
            continue
        if key == "properties" and isinstance(value, Mapping):
            result[key] = {
                name: _without_schema_composition(child)
                for name, child in value.items() if isinstance(child, Mapping)
            }
        elif key == "additionalProperties" and isinstance(value, Mapping):
            result[key] = _without_schema_composition(value)
        elif key == "items" and isinstance(value, Mapping):
            result[key] = _without_schema_composition(value)
        else:
            result[key] = value
    if "const" in schema:
        result["enum"] = [schema["const"]]
    if "type" not in result:
        alternatives = schema.get("oneOf", schema.get("anyOf"))
        if isinstance(alternatives, (list, tuple)) and alternatives:
            types = {
                item.get("type") for item in alternatives
                if isinstance(item, Mapping) and isinstance(item.get("type"), str)
            }
            if len(types) == 1:
                result["type"] = types.pop()
    return result


def _validate_http_schema(value: Any, schema: Mapping[str, Any], *, depth: int = 0) -> None:
    """Validate canonical schemas while retaining composed-constraint behavior."""
    if depth > 24:
        raise InvalidRequest()
    _validate_schema(value, _without_schema_composition(schema))
    if schema.get("uniqueItems") is True and isinstance(value, list):
        encodings = [json.dumps(item, sort_keys=True, separators=(",", ":"), allow_nan=False) for item in value]
        if len(set(encodings)) != len(encodings):
            raise InvalidRequest()
    if "const" in schema:
        constant = schema["const"]
        if value != constant or type(value) is not type(constant):
            raise InvalidRequest()
    for keyword, exactly_one in (("oneOf", True), ("anyOf", False)):
        alternatives = schema.get(keyword)
        if alternatives is None:
            continue
        if not isinstance(alternatives, (list, tuple)) or not alternatives:
            raise InvalidRequest()
        matches = 0
        for alternative in alternatives:
            if not isinstance(alternative, Mapping):
                raise InvalidRequest()
            try:
                _validate_http_schema(value, alternative, depth=depth + 1)
            except InvalidRequest:
                continue
            matches += 1
        if (exactly_one and matches != 1) or (not exactly_one and matches == 0):
            raise InvalidRequest()
    schema_type = schema.get("type")
    if schema_type == "object" and isinstance(value, Mapping):
        properties = schema.get("properties", {})
        if isinstance(properties, Mapping):
            for name, item in value.items():
                child = properties.get(name)
                if isinstance(child, Mapping):
                    _validate_http_schema(item, child, depth=depth + 1)
                elif isinstance(schema.get("additionalProperties"), Mapping):
                    _validate_http_schema(item, schema["additionalProperties"], depth=depth + 1)
    elif schema_type == "array" and isinstance(value, list):
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for item in value:
                _validate_http_schema(item, item_schema, depth=depth + 1)


def _error(error: BaseException) -> RouteResponse:
    if isinstance(error, GraphReadNotFoundError):
        return RouteResponse({"code": "not_found"}, 404)
    if isinstance(error, (GraphReadUnavailableError, GraphReadTimeoutError)):
        return RouteResponse({"code": "unavailable"}, 503)
    if isinstance(error, GraphReadError):
        return RouteResponse({"code": "invalid_request"}, 400)
    if isinstance(error, McpReadError):
        if error.code == "permission_denied":
            return RouteResponse({"code": "forbidden"}, 403)
        if error.code == "not_found":
            return RouteResponse({"code": "not_found"}, 404)
        if error.code == "read_timeout":
            return RouteResponse({"code": "unavailable"}, 503)
        if error.code == "invalid_input":
            return RouteResponse({"code": "invalid_request"}, 400)
        return RouteResponse({"code": "unavailable"}, 503)
    return _safe_error(error)


async def _catalog(request: Any) -> RouteResponse:
    if request_method(request) != "GET":
        return RouteResponse({"code": "method_not_allowed"}, 405)
    if not _owner_allowed(request):
        return RouteResponse({"code": "forbidden"}, 403)
    try:
        reads, writes = _definitions()
        return RouteResponse({"read": reads, "write": writes})
    except Exception:
        return RouteResponse({"code": "unavailable"}, 503)


async def _call_read(request: Any, env: Any, tool_name: str) -> RouteResponse:
    if request_method(request) != "POST":
        return RouteResponse({"code": "method_not_allowed"}, 405)
    if not _owner_allowed(request):
        return RouteResponse({"code": "forbidden"}, 403)
    try:
        payload = await _json_body(request, limit=MAX_MCP_HTTP_BODY_BYTES)
        definitions, _ = _definitions()
        definition = next((item for item in definitions if item["name"] == tool_name), None)
        if definition is None:
            return RouteResponse({"code": "not_found"}, 404)
        _validate_http_schema(payload, _http_bounded_schema(definition["inputSchema"]))
    except InvalidRequest:
        return RouteResponse({"code": "invalid_request"}, 400)
    except Exception:
        return RouteResponse({"code": "unavailable"}, 503)
    try:
        if tool_name == "search":
            return RouteResponse(await search_mcp(env, payload, owner_id=database.OWNER_ID))
        if tool_name in _ADMIN_READ_TOOLS:
            return RouteResponse(json_value(await call_admin(env, tool_name, payload, owner_id=database.OWNER_ID)))
        async with database.cursor_transaction(env, write=False) as cursor:
            fetch_rows = _fetch_rows(cursor)
            owner_id = database.OWNER_ID
            fetcher = PostgresGraphReadPort(fetch_rows, owner_id=owner_id)
            brief_reader = PostgresGraphBriefReadService(fetch_rows, owner_id=owner_id)
            reads = McpReadSurface(_ReadComposition(fetcher, brief_reader, fetch_rows))
            result = reads.call(tool_name, payload, owner_id=owner_id)
        return RouteResponse(json_value(result))
    except Exception as error:
        record_mcp_failure(error, tool_name)
        return _error(error)


def _search_indexing_status(result: Any) -> str:
    try:
        if result.claimed == 0:
            return "not_attempted"
        if result.failed:
            return "unavailable"
        if result.indexed or result.unchanged:
            return "indexed"
        if result.removed:
            return "not_indexable"
        return "pending"
    except Exception:
        return "unavailable"


async def _call_write(request: Any, env: Any, tool_name: str) -> RouteResponse:
    if request_method(request) != "POST":
        return RouteResponse({"code": "method_not_allowed"}, 405)
    if not _owner_allowed(request):
        return RouteResponse({"code": "forbidden"}, 403)
    try:
        _, definitions = _definitions()
        definition = next((item for item in definitions if item["name"] == tool_name), None)
        if definition is None:
            return RouteResponse({"code": "not_found"}, 404)
        payload = await _json_body(request, limit=MAX_MCP_HTTP_BODY_BYTES)
        _validate_http_schema(payload, _http_bounded_schema(definition["inputSchema"]))
    except InvalidRequest:
        return RouteResponse({"code": "invalid_request"}, 400)
    except Exception:
        return RouteResponse({"code": "unavailable"}, 503)
    try:
        if tool_name in _ADMIN_WRITE_TOOLS:
            return RouteResponse(json_value(await call_admin(env, tool_name, payload, owner_id=database.OWNER_ID)))
        async with database.cursor_transaction(env, write=True) as cursor:
            owner_id = database.OWNER_ID
            if tool_name in _BRIEF_WRITE_TOOLS:
                brief_writer = PostgresIdeaBriefWriteService(cursor, owner_id)
                brief_store = PostgresIdeaBriefStore(brief_writer)
                writes = McpResearchCampaignSurface(brief_writer, brief_store)
                receipt = writes.call(tool_name, payload, owner_id=owner_id)
            else:
                writes = McpWriteSurface(_WriteComposition(
                    PostgresAssetWriteService(cursor, owner_id),
                    PostgresCaptureWriteService(cursor, owner_id),
                    PostgresCitationWriteService(cursor, owner_id),
                ))
                receipt = writes.call(tool_name, payload, owner_id=owner_id)
        # Commit the source record before indexing or candidate processing. A
        # downstream failure must never roll back a successful user write.
        search_status = "not_requested"
        if tool_name in _WRITE_TOOLS and payload.get("egress_policy") == "shareable":
            target_id = getattr(receipt, "target_id", None)
            if (
                isinstance(target_id, str) and target_id and target_id == target_id.strip()
                and len(target_id) <= 200
            ):
                try:
                    indexed = await process_index_queue(
                        env,
                        owner_id=database.OWNER_ID,
                        limit=1,
                        node_id=target_id,
                    )
                    search_status = _search_indexing_status(indexed)
                except Exception:
                    search_status = "unavailable"
            else:
                search_status = "unavailable"
        # Briefs use their existing three-phase candidate processor and are
        # intentionally not sent through the source-record search index path.
        if tool_name in _BRIEF_WRITE_TOOLS:
            receipt = await process_saved_brief(env, receipt, payload.get("relation_candidate_manifest"))
        body = json_value(receipt)
        if tool_name in _WRITE_TOOLS and isinstance(body, dict):
            body["search_indexing"] = {"status": search_status}
        return RouteResponse(body)
    except Exception as error:
        record_mcp_failure(error, tool_name)
        return _error(error)


async def route_mcp_request(request: Any, env: Any) -> RouteResponse | None:
    """Handle the existing owner-bound MCP HTTP contract; leave other routes alone."""
    path = urlsplit(request.url).path
    if path == _PREFIX + "tools":
        return await _catalog(request)
    if not path.startswith(_PREFIX):
        return None
    parts = path[len(_PREFIX):].split("/")
    if len(parts) != 2 or parts[0] not in {"read", "write"} or not parts[1]:
        return RouteResponse({"code": "not_found"}, 404)
    surface, tool_name = parts
    if surface == "read":
        return await _call_read(request, env, tool_name)
    return await _call_write(request, env, tool_name)
