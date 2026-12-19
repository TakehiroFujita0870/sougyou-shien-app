import re
from urllib.parse import urlsplit

import database
from asset_routes import request_method, route_asset_request
from backup_routes import route_backup_request
from idea_routes import route_idea_request
from index_routes import route_index_request
from index_runtime import IndexRunResult
from mcp_routes import route_mcp_request
from maintenance_runtime import INFERENCE_SCOPE, _index_counts, run_scheduled_maintenance
from nebula.founder_graph import Asset, AssetKind
from nebula.founder_graph_mcp import McpReadSurface
from nebula.founder_graph_mcp_write import McpWriteSurface
from nebula.founder_graph_neo4j_codec import json_value
from nebula.founder_graph_read import SearchPage
from nebula.founder_graph_postgres_provenance import read_postgres_graph_provenance
from nebula.founder_graph_postgres_read import PostgresGraphViewStore, PostgresHomeStore
from nebula.founder_graph_postgres_status import PostgresStatusStore
from nebula.local_graph_provenance import GraphProvenanceNotFound
from nebula.local_graph_view import read_local_graph
from nebula.local_home import read_local_home
from nebula.local_overview import read_local_overview
from nebula.local_record_lifecycle import read_local_deleted_records
from workers import Request, Response, WorkerEntrypoint

OWNER_ID = database.OWNER_ID
_INDEX_CRON = "*/15 * * * *"
_DAILY_CRON = "0 1 * * *"


class _BrowserGraphStore(PostgresGraphViewStore):
    """Preserve the owner graph when only the optional citation step times out."""

    def __init__(self, fetch_rows, cursor):
        super().__init__(fetch_rows)
        self.cursor = cursor
        self.citations_unavailable = False

    def read_idea_citations(self, owner_id, idea_ids):
        if not idea_ids:
            return ()
        self.cursor.execute("SAVEPOINT graph_citations")
        try:
            citations = super().read_idea_citations(owner_id, idea_ids)
        except database.dbapi.DatabaseError as error:
            if not any(isinstance(arg, dict) and arg.get("C") == "57014" for arg in error.args):
                raise
            self.cursor.execute("ROLLBACK TO SAVEPOINT graph_citations")
            self.citations_unavailable = True
            citations = ()
        self.cursor.execute("RELEASE SAVEPOINT graph_citations")
        return citations


def _usable_scheduled_env(value):
    try:
        for name in ("HYPERDRIVE", "HYPERDRIVE_WRITE"):
            binding = getattr(value, name, None)
            if binding is None or any(getattr(binding, field, None) is None for field in (
                "host", "port", "user", "password", "database",
            )):
                return False
        if getattr(value, "SEARCH_INFERENCE_SCOPE", None) == INFERENCE_SCOPE:
            return callable(getattr(getattr(value, "AI", None), "run", None))
        return True
    except Exception:
        return False


def _raise_scheduled_failure(status, **counts):
    print("scheduled_maintenance", {"status": status, **counts})
    raise RuntimeError("scheduled maintenance failed") from None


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
        try:
            cron = str(controller.cron)
        except Exception:
            cron = None
        if cron not in {_INDEX_CRON, _DAILY_CRON}:
            _raise_scheduled_failure("invalid")

        try:
            worker_env = getattr(self, "env", None)
        except Exception:
            worker_env = None
        if not _usable_scheduled_env(worker_env):
            worker_env = env

        try:
            result = await run_scheduled_maintenance(worker_env, cron)
        except Exception:
            _raise_scheduled_failure("failed")

        if cron == _INDEX_CRON:
            if isinstance(result, dict) and result.get("status") == "disabled":
                _raise_scheduled_failure("disabled")
            if not isinstance(result, IndexRunResult):
                _raise_scheduled_failure("invalid")
            counts = _index_counts(result, 1)
            if counts is None:
                _raise_scheduled_failure("invalid")
            summary = {
                "claimed": counts["claimed"],
                "completed": counts["succeeded"],
                "requeued": counts["requeued"],
                "failed": counts["failed"],
            }
            status = counts["status"]
            if status != "ok" or result.failed:
                _raise_scheduled_failure(status, **summary)
            print("scheduled_maintenance", {"status": status, **summary})
            return

        if not isinstance(result, dict):
            _raise_scheduled_failure("invalid")
        index = result.get("index")
        graph = result.get("graph")
        if not isinstance(index, dict) or not isinstance(graph, dict):
            _raise_scheduled_failure("invalid")
        status, index_status, graph_status = (
            result.get("status"), index.get("status"), graph.get("status"),
        )
        if status == "disabled":
            _raise_scheduled_failure("disabled")
        if not isinstance(status, str) or status not in {"ok", "partial"}:
            status = "invalid"
        if not isinstance(index_status, str) or index_status not in {"ok", "partial", "skipped", "unavailable", "disabled"}:
            index_status = "invalid"
        if not isinstance(graph_status, str) or graph_status not in {"ok", "partial", "unavailable"}:
            graph_status = "invalid"
        counts = (
            index.get("claimed"), index.get("succeeded"), index.get("requeued"),
            index.get("failed"), graph.get("succeeded"), graph.get("failed"),
        )
        if any(type(count) is not int or not 0 <= count <= 20 for count in counts):
            _raise_scheduled_failure("invalid")
        index_claimed, index_succeeded, index_requeued, index_failed, graph_succeeded, graph_failed = counts
        log_counts = {
            "index_claimed": index_claimed, "index_succeeded": index_succeeded,
            "index_requeued": index_requeued, "graph_succeeded": graph_succeeded,
            "graph_failed": graph_failed,
        }
        failed = (
            status != "ok" or index_status not in {"ok", "skipped"}
            or graph_status != "ok" or index_failed or graph_failed
        )
        if failed and status == "ok":
            status = "partial"
        if status != "ok":
            _raise_scheduled_failure(status, index_status=index_status, graph_status=graph_status, **log_counts)
        print("scheduled_maintenance", {
            "status": status, "index_status": index_status, "graph_status": graph_status, **log_counts,
        })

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
        provenance = re.fullmatch(r"/graph/semantic-edges/([A-Za-z0-9_-]{1,200})/provenance", path)
        if provenance:
            return await self._read_projection(path, assertion_id=provenance.group(1))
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

    async def _read_projection(self, path, *, assertion_id=None):
        try:
            async with database.cursor_transaction(self.env, write=False) as cursor:
                def fetch_rows(sql, params):
                    cursor.execute(sql, params)
                    if cursor.description is None:
                        return ()
                    columns = [column[0] for column in cursor.description]
                    return tuple(dict(zip(columns, row)) for row in cursor.fetchall())

                if assertion_id is not None:
                    projection = read_postgres_graph_provenance(
                        fetch_rows, owner_id=OWNER_ID, assertion_id=assertion_id,
                    )
                elif path == "/home":
                    projection = read_local_home(PostgresHomeStore(fetch_rows), owner_id=OWNER_ID)
                elif path == "/graph":
                    store = _BrowserGraphStore(fetch_rows, cursor)
                    projection = read_local_graph(store, owner_id=OWNER_ID)
                    if store.citations_unavailable:
                        projection["citations_unavailable"] = True
                elif path == "/overview":
                    projection = json_value(read_local_overview(PostgresStatusStore(fetch_rows), owner_id=OWNER_ID))
                elif path == "/graph-processing":
                    projection = {"status": "ready", "counts": PostgresStatusStore(fetch_rows).read_counts(OWNER_ID)}
                else:
                    projection = read_local_deleted_records(PostgresHomeStore(fetch_rows), owner_id=OWNER_ID)
                if not isinstance(projection, dict) or projection.get("status") not in {"ready", "empty"}:
                    raise database.DatabaseUnavailable()
            return Response.json(projection, headers={"cache-control": "no-store"})
        except GraphProvenanceNotFound:
            return Response.json({"code": "not_found"}, status=404, headers={"cache-control": "no-store"})
        except Exception:
            return Response.json({"code": "unavailable"}, status=503)
