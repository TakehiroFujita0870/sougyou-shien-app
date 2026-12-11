"""Bounded HTTP composition for the implemented private Founder Graph MCP tools."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import database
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
from nebula.founder_graph_neo4j_codec import json_value
from nebula.founder_graph_postgres_asset_write import PostgresAssetWriteService
from nebula.founder_graph_postgres_brief_read import PostgresGraphBriefReadService
from nebula.founder_graph_postgres_capture_write import PostgresCaptureWriteService
from nebula.founder_graph_postgres_mcp_read import PostgresGraphReadPort


_PREFIX = "/v1/founder-graph/mcp/"
MAX_MCP_HTTP_BODY_BYTES = 1024 * 1024
_READ_TOOLS = frozenset({"fetch", "fetch_idea_brief"})
_WRITE_TOOLS = frozenset({"capture_asset", "capture_idea", "capture_source"})


class _CatalogPort:
    owner_id = database.OWNER_ID


class _ReadComposition:
    """Join the independently validated fetch and brief readers on one cursor."""

    def __init__(self, fetcher: Any, brief_reader: Any) -> None:
        self.owner_id = database.OWNER_ID
        self._fetcher = fetcher
        self._brief_reader = brief_reader

    def fetch(self, node_id: str, *, owner_id: str):
        return self._fetcher.fetch(node_id, owner_id=owner_id)

    def fetch_idea_brief(self, idea_id: str, *, owner_id: str):
        return self._brief_reader.fetch_idea_brief(idea_id, owner_id=owner_id)


class _WriteComposition:
    """Expose only the three implemented Postgres write operations."""

    def __init__(self, asset_writer: Any, capture_writer: Any) -> None:
        self.owner_id = database.OWNER_ID
        self._asset_writer = asset_writer
        self._capture_writer = capture_writer

    def put_node(self, node: Any, **kwargs: Any):
        return self._asset_writer.put_node(node, **kwargs)

    def capture_idea(self, *args: Any, **kwargs: Any):
        return self._capture_writer.capture_idea(*args, **kwargs)

    def capture_source(self, *args: Any, **kwargs: Any):
        return self._capture_writer.capture_source(*args, **kwargs)


def _definitions() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    reads = McpReadSurface(_CatalogPort()).tool_definitions()
    writes = McpWriteSurface(_CatalogPort()).tool_definitions()
    read_tools = [json_value(item) for item in reads if item.get("name") in _READ_TOOLS]
    write_tools = [json_value(item) for item in writes if item.get("name") in _WRITE_TOOLS]
    if {item.get("name") for item in read_tools} != _READ_TOOLS or {item.get("name") for item in write_tools} != _WRITE_TOOLS:
        raise RuntimeError("MCP tool definitions are incomplete")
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


def _error(error: BaseException) -> RouteResponse:
    if isinstance(error, McpReadError):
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
        _validate_schema(payload, _http_bounded_schema(definition["inputSchema"]))
    except InvalidRequest:
        return RouteResponse({"code": "invalid_request"}, 400)
    except Exception:
        return RouteResponse({"code": "unavailable"}, 503)
    try:
        async with database.cursor_transaction(env, write=False) as cursor:
            fetch_rows = _fetch_rows(cursor)
            owner_id = database.OWNER_ID
            fetcher = PostgresGraphReadPort(fetch_rows, owner_id=owner_id)
            brief_reader = PostgresGraphBriefReadService(fetch_rows, owner_id=owner_id)
            reads = McpReadSurface(_ReadComposition(fetcher, brief_reader))
            result = reads.call(tool_name, payload, owner_id=owner_id)
        return RouteResponse(json_value(result))
    except Exception as error:
        return _error(error)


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
        _validate_schema(payload, _http_bounded_schema(definition["inputSchema"]))
    except InvalidRequest:
        return RouteResponse({"code": "invalid_request"}, 400)
    except Exception:
        return RouteResponse({"code": "unavailable"}, 503)
    try:
        async with database.cursor_transaction(env, write=True) as cursor:
            owner_id = database.OWNER_ID
            writes = McpWriteSurface(_WriteComposition(
                PostgresAssetWriteService(cursor, owner_id),
                PostgresCaptureWriteService(cursor, owner_id),
            ))
            receipt = writes.call(tool_name, payload, owner_id=owner_id)
        return RouteResponse(json_value(receipt))
    except Exception as error:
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
