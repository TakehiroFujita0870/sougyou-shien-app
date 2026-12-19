"""Synthetic entrypoint routing tests without loading the Workers runtime."""
from contextlib import asynccontextmanager
import importlib
import inspect
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import database
from asset_routes import RouteResponse
from index_runtime import IndexRunResult


def _worker_env(*, scope="shareable-only-v1", has_ai=True):
    binding = SimpleNamespace(host="host", port=5432, user="user", password="password", database="db")
    values = {
        "HYPERDRIVE": binding,
        "HYPERDRIVE_WRITE": binding,
        "SEARCH_INFERENCE_SCOPE": scope,
    }
    if has_ai:
        values["AI"] = SimpleNamespace(run=lambda *_args, **_kwargs: None)
    return SimpleNamespace(**values)


def _daily_result(*, index_status="skipped"):
    return {
        "status": "ok",
        "index": {
            "status": index_status, "claimed": 0, "succeeded": 0,
            "held": 0, "failed": 0, "requeued": 0,
        },
        "graph": {
            "status": "ok", "inspected": 0, "succeeded": 0,
            "held": 0, "failed": 0,
        },
    }


class FakeResponse:
    def __init__(self, body, status=200, headers=None):
        self.body = body
        self.status = status
        self.headers = headers or {}

    @staticmethod
    def json(body, status=200, headers=None):
        return FakeResponse(body, status, headers)


class FakeWorkersEntrypoint:
    def __init__(self, ctx=None, env=None):
        self.ctx = ctx
        self.env = env


class FakeWorkersRequest:
    def __init__(self, request):
        self.js_object = SimpleNamespace(method=request.method)
        self.url = request.url
        self.method = request.method
        self.headers = request.headers
        self._request = request

    async def bytes(self):
        return await self._request.bytes()


class FakeRequest:
    def __init__(self, method, path):
        self.method = method
        self.url = "https://private-worker.invalid" + path
        self.headers = {}


def _entry_module():
    stub = ModuleType("workers")
    stub.Response = FakeResponse
    stub.Request = FakeWorkersRequest
    stub.WorkerEntrypoint = FakeWorkersEntrypoint
    with patch.dict(sys.modules, {"workers": stub}):
        return importlib.import_module("entry")


entry = _entry_module()


class EntrypointRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_scheduled_prefers_entrypoint_env_and_normalizes_javascript_cron(self):
        worker_env = _worker_env()
        argument_env = _worker_env()
        worker = entry.Default(env=worker_env)

        class JavascriptCron:
            def __str__(self):
                return "*/15 * * * *"

        controller = SimpleNamespace(cron=JavascriptCron())
        result = IndexRunResult("ok", 1, 1, 0, 0, 0, 0)

        with patch.object(entry, "run_scheduled_maintenance", AsyncMock(return_value=result)) as run, patch(
            "builtins.print",
        ) as log:
            await worker.scheduled(controller, argument_env, object())

        self.assertEqual(list(inspect.signature(entry.Default.scheduled).parameters), ["self", "controller", "env", "ctx"])
        run.assert_awaited_once_with(worker_env, "*/15 * * * *")
        log.assert_called_once_with("scheduled_maintenance", {
            "status": "ok", "claimed": 1, "completed": 1, "requeued": 0, "failed": 0,
        })

    async def test_scheduled_falls_back_to_argument_env_only_when_entrypoint_env_is_missing(self):
        fallback_env = _worker_env()
        worker = entry.Default(env=SimpleNamespace())
        with patch.object(
            entry, "run_scheduled_maintenance", AsyncMock(return_value=_daily_result()),
        ) as run, patch("builtins.print"):
            await worker.scheduled(SimpleNamespace(cron="0 1 * * *"), fallback_env, object())
        run.assert_awaited_once_with(fallback_env, "0 1 * * *")

    async def test_scheduled_disabled_scope_is_failed_without_logging_private_result_fields(self):
        worker_env = _worker_env(scope=None, has_ai=False)
        worker = entry.Default(env=worker_env)
        argument_env = _worker_env()
        with patch.object(
            entry, "run_scheduled_maintenance",
            AsyncMock(return_value={"status": "disabled", "reason": "private node content"}),
        ) as run, patch("builtins.print") as log:
            with self.assertRaisesRegex(RuntimeError, "^scheduled maintenance failed$"):
                await worker.scheduled(SimpleNamespace(cron="*/15 * * * *"), argument_env, object())
        run.assert_awaited_once_with(worker_env, "*/15 * * * *")
        log.assert_called_once_with("scheduled_maintenance", {"status": "disabled"})
        self.assertNotIn("private node content", repr(log.call_args))

    async def test_scheduled_known_requeue_is_reported_without_failing_the_invocation(self):
        worker = entry.Default(env=_worker_env())
        result = IndexRunResult("ok", 1, 0, 0, 0, 1, 0)
        with patch.object(entry, "run_scheduled_maintenance", AsyncMock(return_value=result)), patch(
            "builtins.print",
        ) as log:
            await worker.scheduled(SimpleNamespace(cron="*/15 * * * *"), object(), object())
        log.assert_called_once_with("scheduled_maintenance", {
            "status": "ok", "claimed": 1, "completed": 0, "requeued": 1, "failed": 0,
        })

    async def test_scheduled_partial_index_or_graph_result_is_failed(self):
        worker = entry.Default(env=_worker_env())
        result = IndexRunResult("partial", 1, 0, 0, 0, 0, 1)
        with patch.object(entry, "run_scheduled_maintenance", AsyncMock(return_value=result)), patch(
            "builtins.print",
        ) as log:
            with self.assertRaisesRegex(RuntimeError, "^scheduled maintenance failed$"):
                await worker.scheduled(SimpleNamespace(cron="*/15 * * * *"), object(), object())
        log.assert_called_once_with("scheduled_maintenance", {
            "status": "partial", "claimed": 1, "completed": 0, "requeued": 0, "failed": 1,
        })

        graph_result = _daily_result(index_status="ok")
        graph_result["status"] = "partial"
        graph_result["graph"].update(status="partial", failed=1)
        with patch.object(entry, "run_scheduled_maintenance", AsyncMock(return_value=graph_result)), patch(
            "builtins.print",
        ) as graph_log:
            with self.assertRaisesRegex(RuntimeError, "^scheduled maintenance failed$"):
                await worker.scheduled(SimpleNamespace(cron="0 1 * * *"), object(), object())
        graph_log.assert_called_once_with("scheduled_maintenance", {
            "status": "partial", "index_status": "ok", "graph_status": "partial",
            "index_claimed": 0, "index_succeeded": 0, "index_requeued": 0,
            "graph_succeeded": 0, "graph_failed": 1,
        })

    async def test_daily_disabled_index_scope_is_visible_while_graph_job_can_succeed(self):
        worker = entry.Default(env=_worker_env(scope=None, has_ai=False))
        with patch.object(entry, "run_scheduled_maintenance", AsyncMock(return_value=_daily_result())), patch(
            "builtins.print",
        ) as log:
            await worker.scheduled(SimpleNamespace(cron="0 1 * * *"), object(), object())
        log.assert_called_once_with("scheduled_maintenance", {
            "status": "ok", "index_status": "skipped", "graph_status": "ok",
            "index_claimed": 0, "index_succeeded": 0, "index_requeued": 0,
            "graph_succeeded": 0, "graph_failed": 0,
        })

    async def test_scheduled_runtime_exception_is_redacted_and_marks_invocation_failed(self):
        worker = entry.Default(env=SimpleNamespace())
        with patch.object(
            entry, "run_scheduled_maintenance", AsyncMock(side_effect=RuntimeError("private SQL and node id")),
        ), patch("builtins.print") as log:
            with self.assertRaisesRegex(RuntimeError, "^scheduled maintenance failed$"):
                await worker.scheduled(SimpleNamespace(cron="0 1 * * *"), object(), object())
        log.assert_called_once_with("scheduled_maintenance", {"status": "failed"})
        self.assertNotIn("private SQL and node id", repr(log.call_args))

    async def test_scheduled_rejects_unexpected_cron_without_running_maintenance(self):
        worker = entry.Default(env=SimpleNamespace())
        with patch.object(entry, "run_scheduled_maintenance", AsyncMock()) as run, patch(
            "builtins.print",
        ) as log:
            with self.assertRaisesRegex(RuntimeError, "^scheduled maintenance failed$"):
                await worker.scheduled(SimpleNamespace(cron="*/5 * * * *"), object(), object())
        run.assert_not_awaited()
        log.assert_called_once_with("scheduled_maintenance", {"status": "invalid"})

    async def test_private_backup_returns_ndjson_bytes_without_json_wrapping(self):
        worker = entry.Default(env=object())
        payload = b'{"type":"header"}\n{"type":"trailer"}\n'
        with patch.object(entry, "route_backup_request", AsyncMock(return_value=payload)), patch.object(
            entry, "route_mcp_request", AsyncMock(),
        ) as mcp:
            result = await worker.fetch(FakeRequest("POST", "/backup/export"))
        self.assertEqual(result.body, payload)
        self.assertEqual(result.headers, {"content-type": "application/x-ndjson", "cache-control": "no-store"})
        mcp.assert_not_awaited()

    async def test_domain_mcp_dispatch_precedes_asset_only_catalog_fallback(self):
        worker = entry.Default(env=object())
        response = RouteResponse({"read": [{"name": "fetch"}], "write": [{"name": "capture_idea"}]})
        with patch.object(entry, "route_mcp_request", AsyncMock(return_value=response)) as mcp, patch.object(
            entry, "route_asset_request", AsyncMock(),
        ) as asset:
            result = await worker.fetch(FakeRequest("GET", "/v1/founder-graph/mcp/tools"))
        self.assertEqual((result.status, result.body), (200, response.body))
        self.assertIsInstance(mcp.await_args.args[0], FakeWorkersRequest)
        asset.assert_not_awaited()

    async def test_write_route_dispatches_before_get_only_guard(self):
        worker = entry.Default(env=object())
        response = RouteResponse({"id": "asset-synthetic", "revision": 2, "replayed": False})
        with patch.object(entry, "route_asset_request", AsyncMock(return_value=response)) as route:
            result = await worker.fetch(FakeRequest("PUT", "/assets/asset-synthetic"))
        route.assert_awaited_once()
        self.assertEqual((result.status, result.body), (200, response.body))
        self.assertEqual(result.headers, {"cache-control": "no-store"})
        self.assertIsInstance(route.await_args.args[0], FakeWorkersRequest)

    async def test_existing_home_get_still_uses_the_existing_projection_method(self):
        worker = entry.Default(env=object())
        expected = FakeResponse({"status": "ready", "assets": []})
        worker._read_projection = AsyncMock(return_value=expected)
        result = await worker.fetch(FakeRequest("GET", "/home"))
        self.assertIs(result, expected)
        worker._read_projection.assert_awaited_once_with("/home")

    async def test_home_projection_uses_shared_read_transaction_and_existing_projector(self):
        worker = entry.Default(env=object())
        calls = []

        class Cursor:
            description = None

            def execute(self, *_args):
                pass

        @asynccontextmanager
        async def transaction(_env, *, write=False):
            calls.append(write)
            yield Cursor()

        with (
            patch.object(entry.database, "cursor_transaction", transaction),
            patch.object(entry, "read_local_home", return_value={"status": "ready", "assets": []}) as projector,
        ):
            result = await worker._read_projection("/home")
        projector.assert_called_once()
        self.assertEqual(calls, [False])
        self.assertEqual(result.body, {"status": "ready", "assets": []})

    async def test_only_cancelled_citation_lookup_can_return_a_partial_owner_graph(self):
        worker = entry.Default(env=object())
        commands = []

        class Cursor:
            def execute(self, statement):
                commands.append(statement)

        @asynccontextmanager
        async def transaction(_env, *, write=False):
            self.assertFalse(write)
            yield Cursor()

        def project(store, *, owner_id):
            self.assertEqual(owner_id, entry.OWNER_ID)
            edges = store.read_idea_citations(owner_id, ["idea-1"])
            return {"status": "ready", "nodes": [{"id": "idea-1"}], "edges": list(edges)}

        with patch.object(database, "cursor_transaction", transaction), patch.object(entry, "read_local_graph", project):
            for code in ("57014", "42501"):
                commands.clear()
                error = database.dbapi.DatabaseError({"C": code, "M": "not for the client"})
                with patch.object(entry.PostgresGraphViewStore, "read_idea_citations", side_effect=error):
                    response = await worker._read_projection("/graph")
                if code == "57014":
                    self.assertEqual(response.body, {"status": "ready", "nodes": [{"id": "idea-1"}],
                                                     "edges": [], "citations_unavailable": True})
                    self.assertTrue(any(sql.startswith("ROLLBACK TO SAVEPOINT") for sql in commands))
                else:
                    self.assertEqual(response.status, 503)
                    self.assertEqual(response.body, {"code": "unavailable"})

        # A cancelled base node lookup cannot be mistaken for missing citations.
        with patch.object(database, "cursor_transaction", transaction), patch.object(
            entry.PostgresGraphViewStore, "read_nodes", side_effect=database.dbapi.DatabaseError({"C": "57014"}),
        ):
            response = await worker._read_projection("/graph")
            self.assertEqual(response.status, 503)
            self.assertEqual(response.body, {"code": "unavailable"})

    async def test_provenance_reads_one_current_owner_edge_without_exposing_errors(self):
        worker = entry.Default(env=object())
        path = "/graph/semantic-edges/relation-assertion_ab/provenance"
        calls = []

        @asynccontextmanager
        async def transaction(_env, *, write=False):
            calls.append(write)
            yield object()

        for invalid in ("a%2Fb", "a.b", "a" * 201):
            result = await worker.fetch(FakeRequest("GET", path.replace("relation-assertion_ab", invalid)))
            self.assertEqual(result.status, 404)
        self.assertEqual((await worker.fetch(FakeRequest("POST", path))).status, 405)
        with (
            patch.object(entry.database, "cursor_transaction", transaction),
            patch.object(entry, "read_postgres_graph_provenance") as project,
        ):
            project.return_value = {"status": "ready", "assertion_id": "relation-assertion_ab", "section": None, "evidence": []}
            result = await worker.fetch(FakeRequest("GET", path + "?owner_id=other"))
            self.assertEqual(result.body, project.return_value)
            self.assertEqual(project.call_args.kwargs, {"assertion_id": "relation-assertion_ab", "owner_id": entry.OWNER_ID})
            self.assertEqual(result.headers.get("cache-control"), "no-store")
            for error, code, status in [(entry.GraphProvenanceNotFound("private"), "not_found", 404),
                                        (RuntimeError("private"), "unavailable", 503)]:
                project.side_effect = error
                result = await worker.fetch(FakeRequest("GET", path))
                self.assertEqual((result.body, result.status), ({"code": code}, status))
        self.assertEqual(calls, [False, False, False])

    async def test_health_only_reports_live_select_success(self):
        worker = entry.Default(env=object())

        class Cursor:
            def execute(self, sql):
                self.sql = sql

            def fetchone(self):
                return (1,)

        @asynccontextmanager
        async def transaction(_env, *, write=False):
            self.assertFalse(write)
            cursor = Cursor()
            yield cursor
            self.assertEqual(cursor.sql, "SELECT 1")

        with patch.object(database, "cursor_transaction", transaction):
            result = await worker._health()
        self.assertEqual(result.body, {"status": "ok", "database": "running", "api": "running"})


if __name__ == "__main__":
    unittest.main()
