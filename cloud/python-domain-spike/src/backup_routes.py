"""Private service-binding-only export, never an MCP or browser data route."""
from __future__ import annotations

from urllib.parse import urlsplit

import database
from asset_routes import RouteResponse, _owner_allowed, request_method
from nebula.founder_graph_postgres_backup import export_snapshot
from nebula.founder_graph_postgres_relational import RelationalCursor
from nebula.founder_graph_postgres_relational_backup import export_snapshot as relational_snapshot


async def route_backup_request(request, env) -> bytes | RouteResponse | None:
    if urlsplit(request.url).path != "/backup/export":
        return None
    if request_method(request) != "POST":
        return RouteResponse({"code": "method_not_allowed"}, 405)
    if not _owner_allowed(request):
        return RouteResponse({"code": "forbidden"}, 403)
    try:
        async with database.cursor_transaction(env, write=False) as cursor:
            def fetch_rows(sql, params):
                cursor.execute(sql, params)
                columns = [column[0] for column in cursor.description]
                return tuple(dict(zip(columns, row)) for row in cursor.fetchall())
            export = relational_snapshot if isinstance(cursor, RelationalCursor) else export_snapshot
            content = export(fetch_rows, owner_id=database.OWNER_ID)
        return content
    except Exception:
        return RouteResponse({"code": "unavailable"}, 503)
