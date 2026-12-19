"""Owner-bound HTTP routes for Asset writes and the one available MCP tool."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
from typing import Any, Mapping
from urllib.parse import unquote, urlsplit

import database
from index_runtime import index_committed_record
from nebula.founder_graph import AssetHomeCategory
from nebula.founder_graph_errors import DomainValidationError
from nebula.founder_graph_mcp_write import McpWriteError, McpWriteSurface
from nebula.founder_graph_neo4j_codec import json_value
from nebula.founder_graph_postgres_asset_write import PostgresAssetWriteService
from nebula.founder_graph_write import (
    GraphWriteError,
    GraphWriteNotFoundError,
    IdempotencyConflictError,
    NodeAlreadyExistsError,
    RevisionConflictError,
    WriteReceipt,
)
from nebula.local_home import LocalAssetWriter


MAX_UI_BODY_BYTES = 32 * 1024
MAX_MCP_BODY_BYTES = 32 * 1024
MAX_MCP_IDEMPOTENCY_KEY = 256
_ASSET_TOOL_PATH = "/v1/founder-graph/mcp/write/capture_asset"
_CATALOG_PATH = "/v1/founder-graph/mcp/tools"
_UI_FIELDS = {"name", "description", "expected_revision", "idempotency_key", "category"}
_LIFECYCLE_FIELDS = {"expected_revision", "idempotency_key"}
_UI_CATEGORIES = {"strength", "barrier", "criterion"}


@dataclass(frozen=True, slots=True)
class RouteResponse:
    body: dict[str, Any]
    status: int = 200
    headers: Mapping[str, str] = field(default_factory=lambda: {"cache-control": "no-store"})


class InvalidRequest(ValueError):
    """A malformed or unsupported bounded request."""


def _error(code: str, status: int) -> RouteResponse:
    return RouteResponse({"code": code}, status)


def _owner_allowed(request: Any) -> bool:
    headers = getattr(request, "headers", None)
    return headers is not None and headers.get("x-local-owner-id") == database.OWNER_ID


def _content_length(request: Any, limit: int) -> None:
    headers = getattr(request, "headers", None)
    value = headers.get("content-length") if headers is not None else None
    if value is None:
        return
    if not isinstance(value, str) or len(value) > 8 or not value.isascii() or not value.isdigit():
        raise InvalidRequest()
    if int(value) > limit:
        raise InvalidRequest()


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise InvalidRequest()
        value[key] = item
    return value


def _reject_constant(_value: str) -> None:
    raise InvalidRequest()


async def _json_body(request: Any, *, limit: int) -> dict[str, Any]:
    headers = getattr(request, "headers", None)
    content_type = headers.get("content-type", "") if headers is not None else ""
    if not isinstance(content_type, str) or content_type.split(";", 1)[0].strip().lower() != "application/json":
        raise InvalidRequest()
    _content_length(request, limit)
    read_body = getattr(request, "bytes", None)
    if not callable(read_body):
        raise InvalidRequest()
    try:
        raw = await read_body()
    except Exception:
        raise InvalidRequest() from None
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > limit:
        raise InvalidRequest()
    try:
        value = json.loads(
            bytes(raw).decode("utf-8", errors="strict"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (UnicodeError, ValueError, TypeError, RecursionError):
        raise InvalidRequest() from None
    if not isinstance(value, dict):
        raise InvalidRequest()
    return value


def _bounded_identifier(value: str) -> str:
    try:
        identity = unquote(value, errors="strict")
    except (UnicodeError, ValueError):
        raise InvalidRequest() from None
    if (
        not identity or len(identity) > 200
        or any(ord(character) < 0x20 or ord(character) == 0x7F for character in identity)
    ):
        raise InvalidRequest()
    return identity


def _strict_string(value: Any, *, maximum: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > maximum or (not allow_empty and not value.strip()):
        raise InvalidRequest()
    return value


def _asset_edit(payload: Mapping[str, Any]) -> dict[str, Any]:
    if set(payload) - _UI_FIELDS or not {"name", "description", "expected_revision", "idempotency_key"}.issubset(payload):
        raise InvalidRequest()
    name = _strict_string(payload.get("name"), maximum=200)
    description = _strict_string(payload.get("description"), maximum=4000, allow_empty=True)
    revision = payload.get("expected_revision")
    key = _strict_string(payload.get("idempotency_key"), maximum=128)
    if type(revision) is not int or revision < 1:
        raise InvalidRequest()
    result: dict[str, Any] = {
        "name": name,
        "description": description,
        "expected_revision": revision,
        "idempotency_key": key,
    }
    category = payload.get("category")
    if category is not None:
        if not isinstance(category, str) or category not in _UI_CATEGORIES:
            raise InvalidRequest()
        result["home_category"] = AssetHomeCategory(category)
    return result


def _lifecycle_arguments(payload: Mapping[str, Any]) -> dict[str, Any]:
    if set(payload) != _LIFECYCLE_FIELDS:
        raise InvalidRequest()
    revision = payload.get("expected_revision")
    key = _strict_string(payload.get("idempotency_key"), maximum=128)
    if type(revision) is not int or revision < 1:
        raise InvalidRequest()
    return {"expected_revision": revision, "idempotency_key": key}


def _validate_schema(value: Any, schema: Any, *, property_name: str | None = None, depth: int = 0) -> None:
    if not isinstance(schema, dict) or depth > 24:
        raise InvalidRequest()
    supported = {
        "type", "description", "required", "properties", "additionalProperties",
        "minLength", "maxLength", "enum", "minimum", "maximum", "minItems", "maxItems", "items",
    }
    if set(schema) - supported:
        raise InvalidRequest()
    schema_type = schema.get("type")
    if schema_type == "object":
        if not isinstance(value, dict):
            raise InvalidRequest()
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if (
            not isinstance(properties, dict)
            or any(not isinstance(key, str) or not isinstance(child, dict) for key, child in properties.items())
            or not isinstance(required, list)
            or any(not isinstance(key, str) for key in required)
            or not set(required).issubset(value)
        ):
            raise InvalidRequest()
        extra = set(value) - set(properties)
        additional = schema.get("additionalProperties", True)
        if not isinstance(additional, (bool, dict)):
            raise InvalidRequest()
        if extra and additional is False:
            raise InvalidRequest()
        if extra and isinstance(additional, dict):
            for key in extra:
                _validate_schema(value[key], additional, property_name=key, depth=depth + 1)
        for key, item in value.items():
            if key in properties:
                _validate_schema(item, properties[key], property_name=key, depth=depth + 1)
        return
    if schema_type == "string":
        if not isinstance(value, str):
            raise InvalidRequest()
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 32 * 1024):
            raise InvalidRequest()
        if property_name == "idempotency_key" and len(value) > MAX_MCP_IDEMPOTENCY_KEY:
            raise InvalidRequest()
        if "enum" in schema and value not in schema["enum"]:
            raise InvalidRequest()
        return
    if schema_type == "integer":
        if type(value) is not int or value < schema.get("minimum", value) or value > schema.get("maximum", value):
            raise InvalidRequest()
        return
    if schema_type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise InvalidRequest()
        if value < schema.get("minimum", value) or value > schema.get("maximum", value):
            raise InvalidRequest()
        return
    if schema_type == "boolean":
        if type(value) is not bool:
            raise InvalidRequest()
        return
    if schema_type == "array":
        if not isinstance(value, list) or len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", 32 * 1024):
            raise InvalidRequest()
        items = schema.get("items")
        if items is not None:
            for item in value:
                _validate_schema(item, items, depth=depth + 1)
        return
    if schema_type == "null" and value is None:
        return
    raise InvalidRequest()


class _CatalogOnlyPort:
    owner_id = database.OWNER_ID


def _capture_asset_definition() -> dict[str, Any]:
    definitions = McpWriteSurface(_CatalogOnlyPort()).tool_definitions()
    matches = [item for item in definitions if item.get("name") == "capture_asset"]
    if len(matches) != 1 or not isinstance(matches[0].get("inputSchema"), dict):
        raise RuntimeError("capture_asset definition is unavailable")
    return json_value(matches[0])


def _cause_chain(error: BaseException):
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _safe_error(error: BaseException) -> RouteResponse:
    chain = tuple(_cause_chain(error))
    if any(isinstance(item, (RevisionConflictError, IdempotencyConflictError, NodeAlreadyExistsError)) for item in chain):
        return _error("conflict", 409)
    if any(isinstance(item, GraphWriteNotFoundError) for item in chain):
        return _error("not_found", 404)
    if any(isinstance(item, database.DatabaseUnavailable) for item in chain):
        return _error("unavailable", 503)
    if isinstance(error, McpWriteError):
        if error.code in {"revision_conflict", "idempotency_conflict"}:
            return _error("conflict", 409)
        if error.code == "unknown_tool":
            return _error("not_found", 404)
        if error.code == "not_found":
            return _error("not_found", 404)
        if error.code == "owner_mismatch":
            return _error("forbidden", 403)
        if error.code == "invalid_input":
            if any(isinstance(item, GraphWriteError) for item in chain[1:]):
                return _error("unavailable", 503)
            return _error("invalid_request", 400)
    if isinstance(error, InvalidRequest):
        return _error("invalid_request", 400)
    if isinstance(error, GraphWriteError):
        return _error("unavailable", 503)
    if isinstance(error, (ValueError, TypeError, DomainValidationError)):
        return _error("invalid_request", 400)
    return _error("unavailable", 503)


def _ui_receipt(receipt: WriteReceipt) -> dict[str, Any]:
    return {"id": receipt.target_id, "revision": receipt.revision, "replayed": receipt.replayed}


async def _edit_asset(request: Any, env: Any, asset_id: str) -> RouteResponse:
    if not _owner_allowed(request):
        return _error("forbidden", 403)
    try:
        payload = _asset_edit(await _json_body(request, limit=MAX_UI_BODY_BYTES))
    except InvalidRequest:
        return _error("invalid_request", 400)
    try:
        async with database.cursor_transaction(env, write=True) as cursor:
            writer = LocalAssetWriter(PostgresAssetWriteService(cursor, database.OWNER_ID))
            receipt = writer.save(asset_id, **payload)
            body = _ui_receipt(receipt)
        await index_committed_record(env, receipt)
        return RouteResponse(body)
    except Exception as error:
        return _safe_error(error)


async def _lifecycle(request: Any, env: Any, asset_id: str, action: str) -> RouteResponse:
    if not _owner_allowed(request):
        return _error("forbidden", 403)
    try:
        payload = _lifecycle_arguments(await _json_body(request, limit=MAX_UI_BODY_BYTES))
    except InvalidRequest:
        return _error("invalid_request", 400)
    try:
        async with database.cursor_transaction(env, write=True) as cursor:
            writer = PostgresAssetWriteService(cursor, database.OWNER_ID)
            command = {"archive": writer.archive_asset, "restore": writer.restore_asset}[action]
            receipt = command(asset_id, **payload)
            body = _ui_receipt(receipt)
        if action != "archive":
            await index_committed_record(env, receipt)
        return RouteResponse(body)
    except Exception as error:
        return _safe_error(error)


async def _capture_asset(request: Any, env: Any) -> RouteResponse:
    if not _owner_allowed(request):
        return _error("forbidden", 403)
    try:
        arguments = await _json_body(request, limit=MAX_MCP_BODY_BYTES)
        definition = _capture_asset_definition()
        _validate_schema(arguments, definition["inputSchema"])
        if not arguments["name"].strip() or not arguments["idempotency_key"].strip():
            raise InvalidRequest()
    except (InvalidRequest, KeyError):
        return _error("invalid_request", 400)
    except Exception:
        return _error("unavailable", 503)
    try:
        async with database.cursor_transaction(env, write=True) as cursor:
            writer = PostgresAssetWriteService(cursor, database.OWNER_ID)
            receipt = McpWriteSurface(writer).call("capture_asset", arguments, owner_id=database.OWNER_ID)
            body = json_value(receipt)
        return RouteResponse(body)
    except Exception as error:
        return _safe_error(error)


def request_method(request: Any) -> str:
    js_request = getattr(request, "js_object", None)
    raw_method = getattr(js_request, "method", None) if js_request is not None else None
    if raw_method is not None:
        return str(raw_method)
    value = getattr(request, "method", "GET")
    return value.value if hasattr(value, "value") else str(value)


async def route_asset_request(request: Any, env: Any) -> RouteResponse | None:
    """Handle only the new fixed Asset routes; leave existing GET projections alone."""
    path = urlsplit(request.url).path
    method = request_method(request)

    if path == _CATALOG_PATH:
        if method != "GET":
            return _error("method_not_allowed", 405)
        if not _owner_allowed(request):
            return _error("forbidden", 403)
        try:
            return RouteResponse({"read": [], "write": [_capture_asset_definition()]})
        except Exception:
            return _error("unavailable", 503)

    if path == _ASSET_TOOL_PATH:
        if method != "POST":
            return _error("method_not_allowed", 405)
        return await _capture_asset(request, env)

    if path.startswith("/assets/"):
        if method != "PUT":
            return _error("method_not_allowed", 405)
        parts = path.split("/")
        if len(parts) != 3 or not parts[2]:
            return _error("not_found", 404)
        try:
            asset_id = _bounded_identifier(parts[2])
        except InvalidRequest:
            return _error("invalid_request", 400)
        return await _edit_asset(request, env, asset_id)

    if path.startswith("/records/asset/"):
        if method != "POST":
            return _error("method_not_allowed", 405)
        parts = path.split("/")
        if len(parts) != 5 or parts[1:3] != ["records", "asset"] or parts[3] == "":
            return _error("not_found", 404)
        action = parts[4]
        if action not in {"archive", "restore"}:
            return _error("not_found", 404)
        try:
            asset_id = _bounded_identifier(parts[3])
        except InvalidRequest:
            return _error("invalid_request", 400)
        return await _lifecycle(request, env, asset_id, action)

    if path.startswith("/v1/founder-graph/mcp/"):
        return _error("not_found", 404)
    return None
