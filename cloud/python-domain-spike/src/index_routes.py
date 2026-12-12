"""Private owner-only control for bounded index backfill and processing."""
from urllib.parse import urlsplit

import database
from asset_routes import InvalidRequest, RouteResponse, _json_body, _owner_allowed, _validate_schema, request_method
from index_runtime import process_index_queue, queue_index_backfill_page
from nebula.founder_graph_neo4j_codec import json_value
from nebula.founder_graph_postgres_index import GraphIndexInvalidRequest


async def route_index_request(request, env):
    path = urlsplit(request.url).path
    if path not in {"/search-index/run", "/search-index/backfill"}:
        return None
    if request_method(request) != "POST":
        return RouteResponse({"code": "method_not_allowed"}, 405)
    if not _owner_allowed(request):
        return RouteResponse({"code": "forbidden"}, 403)
    schema = {"type": "object", "additionalProperties": False, "properties": {
        "limit": {"type": "integer", "minimum": 1, "maximum": 20},
    }}
    if path.endswith("/backfill"):
        schema["properties"]["after_node_id"] = {"type": "string", "minLength": 1, "maxLength": 200}
    try:
        payload = await _json_body(request, limit=4096)
        _validate_schema(payload, schema)
        if path.endswith("/backfill"):
            page = await queue_index_backfill_page(env, owner_id=database.OWNER_ID,
                after_node_id=payload.get("after_node_id"), limit=payload.get("limit", 20))
            return RouteResponse({"queued": len(page.node_ids), "next_cursor": page.next_cursor})
        result = await process_index_queue(env, owner_id=database.OWNER_ID, limit=payload.get("limit", 1))
        return RouteResponse(json_value(result))
    except (InvalidRequest, GraphIndexInvalidRequest):
        return RouteResponse({"code": "invalid_request"}, 400)
    except Exception:
        return RouteResponse({"code": "unavailable"}, 503)
