from urllib.parse import urlsplit

import database
from asset_routes import request_method, route_asset_request
from backup_routes import route_backup_request
from idea_routes import route_idea_request
from index_routes import route_index_request
from mcp_routes import route_mcp_request
from maintenance_runtime import run_scheduled_maintenance
from nebula.founder_graph import Asset, AssetKind
from nebula.founder_graph_mcp import McpReadSurface
from nebula.founder_graph_mcp_write import McpWriteSurface
from nebula.founder_graph_neo4j_codec import json_value
from nebula.founder_graph_read import SearchPage
from nebula.founder_graph_postgres_read import PostgresGraphViewStore, PostgresHomeStore
from nebula.founder_graph_postgres_status import PostgresStatusStore
from nebula.local_graph_view import read_local_graph
from nebula.local_home import read_local_home
from nebula.local_overview import read_local_overview
from nebula.local_record_lifecycle import read_local_deleted_records
from workers import Request, Response, WorkerEntrypoint

OWNER_ID = database.OWNER_ID


class SyntheticWritePort:
    owner_id = OWNER_ID

    def __init__(self):
        self.asset = None

    def put_node(self, node, **_kwargs):
        self.asset = node


class SyntheticReadPort:
    owner_id = OWNER_ID

    def __init__(self):
        self.query = None

    def search(self, query, *, owner_id, limit=20, cursor=None, timeout_ms=1000):
        if owner_id != self.owner_id:
            raise ValueError("owner mismatch")
        self.query = query
        return SearchPage(hits=(), next_cursor=None)


class Default(WorkerEntrypoint):
    async def scheduled(self, controller, env, ctx):
        await run_scheduled_maintenance(env, controller.cron)

    async def fetch(self, request):
        if not isinstance(request, Request):
            request = Request(request)
        path = urlsplit(request.url).path
        backup_response = await route_backup_request(request, getattr(self, "env", None))
        if isinstance(backup_response, bytes):
            return Response(backup_response, headers={"content-type": "application/x-ndjson", "cache-control": "no-store"})
        if backup_response is not None:
            return Response.json(backup_response.body, status=backup_response.status, headers=dict(backup_response.headers))
        for route in (route_mcp_request, route_asset_request, route_idea_request, route_index_request):
            route_response = await route(request, getattr(self, "env", None))
            if route_response is not None:
                return Response.json(
                    route_response.body,
                    status=route_response.status,
                    headers=dict(route_response.headers),
                )
        if request_method(request) != "GET":
            return Response.json({"code": "method_not_allowed"}, status=405)
        if path == "/health":
            return await self._health()
        if path in {"/home", "/graph", "/overview", "/graph-processing", "/deleted-records"}:
            return await self._read_projection(path)
        if path not in {"/", "/spike"}:
            return Response.json({"code": "not_found"}, status=404)

        writes = SyntheticWritePort()
        write_surface = McpWriteSurface(writes)
        definitions = {item["name"]: item for item in write_surface.tool_definitions()}
        schema = definitions["capture_asset"]["inputSchema"]
        arguments = {
            "name": "Synthetic Worker Asset",
            "kind": AssetKind.KNOWLEDGE.value,
            "summary": "Synthetic domain validation only.",
            "idempotency_key": "python-worker-domain-spike-v1",
        }
        if not set(schema["required"]).issubset(arguments):
            raise ValueError("synthetic asset does not satisfy the MCP schema")
        if schema.get("additionalProperties") is False and set(arguments) - set(schema["properties"]):
            raise ValueError("synthetic asset has fields outside the MCP schema")
        write_surface.call("capture_asset", arguments, owner_id=OWNER_ID)
        if not isinstance(writes.asset, Asset):
            raise TypeError("MCP capture did not construct the existing Asset type")

        rlock_api_smoke = False
        try:
            from threading import RLock

            lock = RLock()
            lock.acquire()
            lock.release()
            rlock_api_smoke = True
        except Exception:
            pass

        reads = SyntheticReadPort()
        result = McpReadSurface(reads).call("search", {"query": "synthetic spike"}, owner_id=OWNER_ID)
        lexical_api_smoke = False
        try:
            from lexical import japanese_lexical_query
            lexical_query = japanese_lexical_query("福島で小さく創業したい")
            # ICU dictionaries can differ; check useful words, not identical
            # segmentation across Node and the deployed Python Worker.
            lexical_api_smoke = '"福島"' in lexical_query and '"創業"' in lexical_query
        except Exception:
            pass
        return Response.json({
            "asset_validated": True,
            "asset_kind": writes.asset.kind.value,
            "persisted": False,
            "rlock_api_smoke": rlock_api_smoke,
            "lexical_api_smoke": lexical_api_smoke,
            "read_query": reads.query,
            "read_results": len(result["results"]),
            "write_tool_count": len(definitions),
        })

    async def _health(self):
        try:
            async with database.cursor_transaction(self.env, write=False) as cursor:
                cursor.execute("SELECT 1")
                row = cursor.fetchone()
                if row is None or row[0] != 1:
                    raise database.DatabaseUnavailable()
            return Response.json({"status": "ok", "database": "running", "api": "running"})
        except Exception:
            return Response.json({"code": "unavailable"}, status=503)

    async def _read_projection(self, path):
        try:
            async with database.cursor_transaction(self.env, write=False) as cursor:
                def fetch_rows(sql, params):
                    cursor.execute(sql, params)
                    if cursor.description is None:
                        return ()
                    columns = [column[0] for column in cursor.description]
                    return tuple(dict(zip(columns, row)) for row in cursor.fetchall())

                if path == "/home":
                    projection = read_local_home(PostgresHomeStore(fetch_rows), owner_id=OWNER_ID)
                elif path == "/graph":
                    projection = read_local_graph(PostgresGraphViewStore(fetch_rows), owner_id=OWNER_ID)
                elif path == "/overview":
                    projection = json_value(read_local_overview(PostgresStatusStore(fetch_rows), owner_id=OWNER_ID))
                elif path == "/graph-processing":
                    projection = {"status": "ready", "counts": PostgresStatusStore(fetch_rows).read_counts(OWNER_ID)}
                else:
                    projection = read_local_deleted_records(PostgresHomeStore(fetch_rows), owner_id=OWNER_ID)
                if not isinstance(projection, dict) or projection.get("status") not in {"ready", "empty"}:
                    raise database.DatabaseUnavailable()
            return Response.json(projection)
        except Exception:
            return Response.json({"code": "unavailable"}, status=503)
