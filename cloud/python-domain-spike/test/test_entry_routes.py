"""Synthetic entrypoint routing tests without loading the Workers runtime."""
from contextlib import asynccontextmanager
import importlib
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import database
from asset_routes import RouteResponse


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
