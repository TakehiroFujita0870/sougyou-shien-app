import asyncio
from urllib.parse import urlsplit

from pg8000 import dbapi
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
from workers import Response, WorkerEntrypoint

OWNER_ID = "owner-mvp"
_DB_LOCK = asyncio.Lock()
dbapi.paramstyle = "pyformat"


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
    async def fetch(self, request):
        path = urlsplit(request.url).path
        if getattr(request, "method", "GET") != "GET":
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
        return Response.json({
            "asset_validated": True,
            "asset_kind": writes.asset.kind.value,
            "persisted": False,
            "rlock_api_smoke": rlock_api_smoke,
            "read_query": reads.query,
            "read_results": len(result["results"]),
            "write_tool_count": len(definitions),
        })

    async def _health(self):
        async with _DB_LOCK:
            connection = None
            cursor = None
            try:
                hyperdrive = getattr(getattr(self, "env", None), "HYPERDRIVE", None)
                if hyperdrive is None:
                    return Response.json({"code": "unavailable"}, status=503)
                values = tuple(getattr(hyperdrive, key, None) for key in ("host", "port", "user", "password", "database"))
                if any(value is None for value in values):
                    return Response.json({"code": "unavailable"}, status=503)
                host, port, user, password, database = values
                connection = dbapi.connect(
                    host=host,
                    port=int(port),
                    user=user,
                    password=password,
                    database=database,
                    timeout=10,
                )
                cursor = connection.cursor()
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                cursor.execute("SET LOCAL statement_timeout = '5000ms'")
                cursor.execute("SELECT 1")
                row = cursor.fetchone()
                if row is None or row[0] != 1:
                    connection.rollback()
                    return Response.json({"code": "unavailable"}, status=503)
                connection.commit()
                return Response.json({"status": "ok", "database": "running", "api": "running"})
            except Exception:
                if connection is not None:
                    try:
                        connection.rollback()
                    except Exception:
                        pass
                return Response.json({"code": "unavailable"}, status=503)
            finally:
                if cursor is not None:
                    try:
                        cursor.close()
                    except Exception:
                        pass
                if connection is not None:
                    try:
                        connection.close()
                    except Exception:
                        pass

    async def _read_projection(self, path):
        async with _DB_LOCK:
            connection = None
            cursor = None
            try:
                hyperdrive = getattr(getattr(self, "env", None), "HYPERDRIVE", None)
                if hyperdrive is None:
                    return Response.json({"code": "unavailable"}, status=503)
                values = tuple(getattr(hyperdrive, key, None) for key in ("host", "port", "user", "password", "database"))
                if any(value is None for value in values):
                    return Response.json({"code": "unavailable"}, status=503)
                host, port, user, password, database = values
                connection = dbapi.connect(
                    host=host,
                    port=int(port),
                    user=user,
                    password=password,
                    database=database,
                    timeout=10,
                )
                cursor = connection.cursor()
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                cursor.execute("SET LOCAL statement_timeout = '5000ms'")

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
                    connection.rollback()
                    return Response.json({"code": "unavailable"}, status=503)
                connection.commit()
                return Response.json(projection)
            except Exception:
                if connection is not None:
                    try:
                        connection.rollback()
                    except Exception:
                        pass
                return Response.json({"code": "unavailable"}, status=503)
            finally:
                if cursor is not None:
                    try:
                        cursor.close()
                    except Exception:
                        pass
                if connection is not None:
                    try:
                        connection.close()
                    except Exception:
                        pass
