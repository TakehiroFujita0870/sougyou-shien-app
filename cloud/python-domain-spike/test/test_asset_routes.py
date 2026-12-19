import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import asset_routes
from nebula.founder_graph_postgres_asset_write import PostgresAssetWriteService as ActualAssetWriteService
import database
import index_runtime
from nebula.founder_graph import AssetKind
from nebula.founder_graph_write import (
    GraphWriteError,
    GraphWriteNotFoundError,
    IdempotencyConflictError,
    RevisionConflictError,
    WriteReceipt,
)


OWNER = "owner-mvp"
BASE = "https://private-worker.invalid"


class FakeRequest:
    def __init__(self, method, path, body=None, headers=None):
        self.method = method
        self.url = BASE + path
        self.headers = {key.lower(): value for key, value in (headers or {}).items()}
        self.raw_body = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else b""
        self.bytes_read = 0

    async def bytes(self):
        self.bytes_read += 1
        return self.raw_body


class RecordingPort:
    owner_id = OWNER

    def __init__(self):
        self.calls = []
        self.error = None

    def _receipt(self, operation, record_id, revision, key):
        if self.error:
            raise self.error
        self.calls.append((operation, record_id, revision, key))
        return WriteReceipt(operation, record_id, "asset", revision, key, replayed=False)

    def revise_asset(self, *, asset_id, name, description, expected_revision, idempotency_key, home_category=None):
        self.calls.append(("revise_asset", asset_id, name, description, expected_revision, idempotency_key, home_category))
        if self.error:
            raise self.error
        return WriteReceipt("revise_asset", asset_id, "asset", expected_revision + 1, idempotency_key)

    def archive_asset(self, asset_id, *, expected_revision, idempotency_key):
        return self._receipt("archive_asset", asset_id, expected_revision + 1, idempotency_key)

    def restore_asset(self, asset_id, *, expected_revision, idempotency_key):
        return self._receipt("restore_asset", asset_id, expected_revision + 1, idempotency_key)

    def put_node(self, node, *, idempotency_key, operation="put_node", **_kwargs):
        self.calls.append((operation, node, idempotency_key))
        if self.error:
            raise self.error
        return WriteReceipt(operation, node.id, "asset", 1, idempotency_key)


class FakeCursor:
    def __init__(self):
        self.statements = []
        self.closed = False

    def execute(self, sql, params=None):
        self.statements.append((sql, params))

    def fetchone(self):
        return ("5s", False)

    def fetchall(self):
        return []

    def close(self):
        self.closed = True


class FakeConnection:
    def __init__(self, *, fail_commit=False):
        self.db_cursor = FakeCursor()
        self.fail_commit = fail_commit
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self):
        return self.db_cursor

    def commit(self):
        if self.fail_commit:
            raise RuntimeError("private commit diagnostic")
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class AssetRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.port = RecordingPort()
        self.transactions = []

        @asynccontextmanager
        async def fake_transaction(_env, *, write=False):
            self.transactions.append(write)
            yield FakeCursor()

        self.transaction_patch = patch.object(asset_routes.database, "cursor_transaction", fake_transaction)
        self.transaction_patch.start()
        self.adapter_patch = patch.object(asset_routes, "PostgresAssetWriteService", lambda _cursor, _owner: self.port)
        self.adapter_patch.start()

    def tearDown(self):
        self.transaction_patch.stop()
        self.adapter_patch.stop()

    def request(self, method, path, body=None, *, owner=OWNER, content_type="application/json", headers=None):
        values = {"X-Local-Owner-Id": owner}
        if content_type is not None:
            values["Content-Type"] = content_type
        if headers:
            values.update(headers)
        return FakeRequest(method, path, body, values)

    async def test_real_asset_adapter_interface_supports_lifecycle_without_idea_methods(self):
        self.assertFalse(hasattr(ActualAssetWriteService, "archive_idea"))
        self.assertFalse(hasattr(ActualAssetWriteService, "restore_idea"))
        for action in ("archive", "restore"):
            receipt = WriteReceipt(f"{action}_asset", "asset-current", "asset", 2, f"{action}-actual")
            with patch.object(asset_routes, "PostgresAssetWriteService", ActualAssetWriteService), patch.object(
                ActualAssetWriteService, f"{action}_asset", autospec=True, return_value=receipt,
            ) as command:
                result = await asset_routes.route_asset_request(self.request(
                    "POST", f"/records/asset/asset-current/{action}",
                    {"expected_revision": 1, "idempotency_key": f"{action}-actual"},
                ), object())
            self.assertEqual((result.status, result.body["revision"]), (200, 2))
            self.assertIsInstance(command.call_args.args[0], ActualAssetWriteService)
            self.assertEqual(command.call_args.args[1], "asset-current")

    async def test_asset_edit_uses_only_approved_fields_and_returns_minimal_receipt(self):
        request = self.request("PUT", "/assets/asset-1", {
            "name": "Edited", "description": "Summary", "expected_revision": 4,
            "idempotency_key": "edit-1", "category": "criterion",
        })
        result = await asset_routes.route_asset_request(request, object())
        self.assertEqual((result.status, result.body), (200, {"id": "asset-1", "revision": 5, "replayed": False}))
        call = self.port.calls[0]
        self.assertEqual(call[:6], ("revise_asset", "asset-1", "Edited", "Summary", 4, "edit-1"))
        self.assertEqual(call[6].value, "criterion")
        self.assertEqual(self.transactions, [True])

    async def test_refresh_only_new_asset_after_commit_and_keep_success_on_index_failure(self):
        env = object()
        events = []

        @asynccontextmanager
        async def transaction(_env, *, write):
            yield FakeCursor()
            events.append("commit")

        async def unavailable(*args, **kwargs):
            events.append("index")
            raise RuntimeError("private error")

        receipt = WriteReceipt("revise_asset", "asset-new", "asset", 5, "edit-1")
        with patch.object(database, "cursor_transaction", transaction), patch.object(
            self.port, "revise_asset", return_value=receipt,
        ), patch.object(index_runtime, "process_index_queue", side_effect=unavailable) as indexer:
            result = await asset_routes.route_asset_request(self.request("PUT", "/assets/asset-old", {
                "name": "Edited", "description": "Summary", "expected_revision": 4,
                "idempotency_key": "edit-1",
            }), env)
        self.assertEqual(events, ["commit", "index"])
        indexer.assert_awaited_once_with(env, owner_id=OWNER, limit=1, node_id="asset-new")
        self.assertEqual((result.status, result.body), (200, {"id": "asset-new", "revision": 5, "replayed": False}))

    async def test_archive_and_failed_commit_never_refresh_restore_does(self):
        env = object()

        @asynccontextmanager
        async def failed(_env, *, write):
            yield FakeCursor()
            raise database.DatabaseUnavailable()

        async def send(action):
            return await asset_routes.route_asset_request(self.request("POST", f"/records/asset/id/{action}", {
                "expected_revision": 1, "idempotency_key": action,
            }), env)

        with patch.object(index_runtime, "process_index_queue") as indexer:
            self.assertEqual((await send("archive")).status, 200)
            with patch.object(database, "cursor_transaction", failed):
                self.assertEqual((await send("restore")).status, 503)
            indexer.assert_not_awaited()
            self.assertEqual((await send("restore")).status, 200)
            indexer.assert_awaited_once_with(env, owner_id=OWNER, limit=1, node_id="id")

    async def test_missing_or_malformed_receipt_never_claims_unrelated_work(self):
        with patch.object(index_runtime, "process_index_queue") as indexer:
            for value in (None, "", 0, " id", "x" * 201):
                status = await index_runtime.index_committed_record(object(), SimpleNamespace(target_id=value))
                self.assertEqual(status, "unavailable")
            indexer.assert_not_awaited()

    async def test_encoded_slash_asset_id_matches_the_existing_client_contract(self):
        request = self.request("PUT", "/assets/asset%2F1", {
            "name": "Edited", "description": "Summary", "expected_revision": 4,
            "idempotency_key": "edit-slash",
        })
        result = await asset_routes.route_asset_request(request, object())
        self.assertEqual(result.status, 200)
        self.assertEqual(self.port.calls[0][1], "asset/1")

    async def test_unrecognized_http_method_is_safe_405_without_reading_body(self):
        request = self.request("BREW", "/assets/asset-1", {"invalid": "unused"})
        result = await asset_routes.route_asset_request(request, object())
        self.assertEqual((result.status, result.body), (405, {"code": "method_not_allowed"}))
        self.assertEqual(request.bytes_read, 0)
        self.assertEqual(self.transactions, [])

    async def test_asset_edit_rejects_unknown_fields_and_bad_revision_before_database(self):
        unknown = self.request("PUT", "/assets/asset-1", {
            "name": "Edited", "description": "", "expected_revision": 1,
            "idempotency_key": "edit-1", "egress_policy": "shareable",
        })
        bad_revision = self.request("PUT", "/assets/asset-1", {
            "name": "Edited", "description": "", "expected_revision": True,
            "idempotency_key": "edit-1",
        })
        for request in (unknown, bad_revision):
            result = await asset_routes.route_asset_request(request, object())
            self.assertEqual(result.status, 400)
        self.assertEqual(self.transactions, [])
        self.assertEqual(self.port.calls, [])

    async def test_other_owner_malformed_json_and_oversize_are_rejected_before_database(self):
        other = self.request("PUT", "/assets/asset-1", {"name": "x"}, owner="owner-other")
        malformed = FakeRequest("PUT", "/assets/asset-1", b"{", {
            "x-local-owner-id": OWNER, "content-type": "application/json",
        })
        oversized = FakeRequest("POST", "/v1/founder-graph/mcp/write/capture_asset", b"x" * 32769, {
            "x-local-owner-id": OWNER, "content-type": "application/json", "content-length": "32769",
        })
        for request in (other, malformed, oversized):
            result = await asset_routes.route_asset_request(request, object())
            self.assertIn(result.status, (400, 403))
        self.assertEqual(oversized.bytes_read, 0)
        self.assertEqual(self.transactions, [])

    async def test_lifecycle_archive_and_restore_use_existing_writer_with_revision_and_key(self):
        for action in ("archive", "restore"):
            request = self.request("POST", f"/records/asset/asset-1/{action}", {
                "expected_revision": 3, "idempotency_key": f"{action}-1",
            })
            result = await asset_routes.route_asset_request(request, object())
            self.assertEqual(result.status, 200)
            self.assertEqual(result.body["id"], "asset-1")
        self.assertEqual(self.port.calls, [
            ("archive_asset", "asset-1", 4, "archive-1"),
            ("restore_asset", "asset-1", 4, "restore-1"),
        ])
        self.assertEqual(self.transactions, [True, True])

    async def test_capture_asset_uses_existing_mcp_schema_surface_and_receipt(self):
        request = self.request("POST", "/v1/founder-graph/mcp/write/capture_asset", {
            "name": "Synthetic", "kind": AssetKind.KNOWLEDGE.value, "idempotency_key": "capture-1",
            "summary": "synthetic only",
        })
        result = await asset_routes.route_asset_request(request, object())
        self.assertEqual(result.status, 200)
        self.assertEqual(result.body["operation"], "capture_asset")
        self.assertEqual(result.body["target_type"], "asset")
        self.assertEqual(result.body["idempotency_key"], "capture-1")
        self.assertEqual(self.port.calls[0][0], "capture_asset")
        self.assertEqual(self.port.calls[0][1].description, "synthetic only")
        self.assertEqual(self.transactions, [True])

    async def test_mcp_catalog_advertises_only_capture_asset_without_database_access(self):
        request = self.request("GET", "/v1/founder-graph/mcp/tools", body=None)
        result = await asset_routes.route_asset_request(request, object())
        self.assertEqual(result.status, 200)
        self.assertEqual(result.body["read"], [])
        self.assertEqual([item["name"] for item in result.body["write"]], ["capture_asset"])
        self.assertEqual(self.transactions, [])

    async def test_mcp_unknown_field_is_rejected_before_database(self):
        request = self.request("POST", "/v1/founder-graph/mcp/write/capture_asset", {
            "name": "Synthetic", "kind": AssetKind.KNOWLEDGE.value,
            "idempotency_key": "capture-1", "private_notes": "must not be accepted",
        })
        result = await asset_routes.route_asset_request(request, object())
        self.assertEqual(result.status, 400)
        self.assertEqual(self.transactions, [])
        self.assertEqual(self.port.calls, [])

    async def test_conflict_and_backend_failures_are_safe(self):
        request = self.request("PUT", "/assets/asset-1", {
            "name": "Edited", "description": "Summary", "expected_revision": 1,
            "idempotency_key": "edit-1",
        })
        self.port.error = RevisionConflictError("private revision detail")
        result = await asset_routes.route_asset_request(request, object())
        self.assertEqual((result.status, result.body), (409, {"code": "conflict"}))
        self.assertNotIn("private", json.dumps(result.body))

        @asynccontextmanager
        async def unavailable(_env, *, write=False):
            raise database.DatabaseUnavailable()
            yield None

        with patch.object(asset_routes.database, "cursor_transaction", unavailable):
            result = await asset_routes.route_asset_request(request, object())
        self.assertEqual((result.status, result.body), (503, {"code": "unavailable"}))

    async def test_mcp_adapter_database_error_is_not_misreported_as_invalid_input(self):
        request = self.request("POST", "/v1/founder-graph/mcp/write/capture_asset", {
            "name": "Synthetic", "kind": AssetKind.KNOWLEDGE.value,
            "idempotency_key": "capture-db-failure",
        })
        self.port.error = GraphWriteError("private database diagnostic")
        result = await asset_routes.route_asset_request(request, object())
        self.assertEqual((result.status, result.body), (503, {"code": "unavailable"}))
        self.assertNotIn("private", json.dumps(result.body))

    async def test_existing_home_get_is_not_claimed_by_asset_router(self):
        request = self.request("GET", "/home", body=None)
        self.assertIsNone(await asset_routes.route_asset_request(request, object()))
        self.assertEqual(self.transactions, [])


class DatabaseTransactionTests(unittest.IsolatedAsyncioTestCase):
    def bindings(self):
        reader = SimpleNamespace(host="db.invalid", port=5432, user="reader", password="synthetic", database="graph")
        writer = SimpleNamespace(host="db.invalid", port=5432, user="writer", password="synthetic", database="graph")
        return SimpleNamespace(HYPERDRIVE=reader, HYPERDRIVE_WRITE=writer)

    async def test_reader_and_writer_transactions_have_distinct_modes_and_cleanup(self):
        connections = []

        def connect(**kwargs):
            connection = FakeConnection()
            connection.kwargs = kwargs
            connections.append(connection)
            return connection

        with patch.object(database.dbapi, "connect", connect):
            async with database.cursor_transaction(self.bindings(), write=False):
                pass
            async with database.cursor_transaction(self.bindings(), write=True):
                pass

        self.assertEqual(connections[0].kwargs["user"], "reader")
        self.assertEqual(connections[1].kwargs["user"], "writer")
        self.assertEqual(connections[0].kwargs["timeout"], 10)
        self.assertTrue(any("REPEATABLE READ READ ONLY" in sql for sql, _ in connections[0].db_cursor.statements))
        self.assertTrue(any("READ COMMITTED READ WRITE" in sql for sql, _ in connections[1].db_cursor.statements))
        for connection in connections:
            self.assertTrue(any("5000ms" in sql for sql, _ in connection.db_cursor.statements))
            self.assertTrue(connection.committed)
            self.assertTrue(connection.db_cursor.closed)
            self.assertTrue(connection.closed)

    async def test_database_marker_selects_one_store_for_the_entire_transaction(self):
        for write in (False, True):
            connection = FakeConnection()
            connection.db_cursor.fetchone = lambda: ("5s", True)
            with patch.object(database.dbapi, "connect", lambda **_kwargs: connection):
                async with database.cursor_transaction(self.bindings(), write=write) as cursor:
                    self.assertIsInstance(cursor, database.RelationalCursor)
                    queries = [sql for sql, _ in connection.db_cursor.statements]
                    self.assertIn("to_regclass", queries[-1])
                    self.assertIn("runtime_receipts IN ACCESS SHARE MODE", queries[-2])
                    self.assertFalse(any("SELECT" in sql for sql in queries[:-2]))
                    cursor.execute("select * from nebula_graph.read_nodes")
                    self.assertIn("nebula_graph.typed_nodes", connection.db_cursor.statements[-1][0])
            self.assertTrue(connection.committed)

    async def test_unknown_database_marker_never_uses_an_older_store(self):
        connection = FakeConnection()
        connection.db_cursor.fetchone = lambda: ("5s", None)
        with patch.object(database.dbapi, "connect", lambda **_kwargs: connection):
            with self.assertRaises(database.DatabaseUnavailable):
                async with database.cursor_transaction(self.bindings(), write=True):
                    self.fail("invalid route")
        self.assertTrue(connection.rolled_back)
        self.assertFalse(connection.committed)

    async def test_commit_failure_rolls_back_closes_and_cannot_succeed(self):
        connection = FakeConnection(fail_commit=True)
        with patch.object(database.dbapi, "connect", lambda **_kwargs: connection):
            with self.assertRaises(database.DatabaseUnavailable):
                async with database.cursor_transaction(self.bindings(), write=True):
                    pass
        self.assertTrue(connection.rolled_back)
        self.assertTrue(connection.db_cursor.closed)
        self.assertTrue(connection.closed)

    async def test_transaction_setup_failure_still_closes_connection_and_cursor(self):
        connection = FakeConnection()

        def fail_setup(*_args, **_kwargs):
            raise RuntimeError("private setup diagnostic")

        connection.db_cursor.execute = fail_setup
        with patch.object(database.dbapi, "connect", lambda **_kwargs: connection):
            with self.assertRaises(database.DatabaseUnavailable):
                async with database.cursor_transaction(self.bindings(), write=True):
                    self.fail("transaction must not be entered")
        self.assertTrue(connection.rolled_back)
        self.assertTrue(connection.db_cursor.closed)
        self.assertTrue(connection.closed)

    async def test_body_failure_rolls_back_and_closes(self):
        connection = FakeConnection()
        with patch.object(database.dbapi, "connect", lambda **_kwargs: connection):
            with self.assertRaisesRegex(ValueError, "synthetic failure"):
                async with database.cursor_transaction(self.bindings(), write=True):
                    raise ValueError("synthetic failure")
        self.assertTrue(connection.rolled_back)
        self.assertFalse(connection.committed)
        self.assertTrue(connection.db_cursor.closed)
        self.assertTrue(connection.closed)

    async def test_concurrent_requests_keep_distinct_connections_without_shared_waiters(self):
        connections = []

        def connect(**_kwargs):
            connection = FakeConnection()
            connections.append(connection)
            return connection

        active = 0
        maximum = 0

        async def use(write):
            nonlocal active, maximum
            async with database.cursor_transaction(self.bindings(), write=write):
                active += 1
                maximum = max(maximum, active)
                await asyncio.sleep(0)
                active -= 1

        with patch.object(database.dbapi, "connect", connect):
            await asyncio.gather(use(False), use(True))
        self.assertEqual(maximum, 2)
        self.assertEqual(len(connections), 2)
        self.assertIsNot(connections[0], connections[1])
        self.assertTrue(all(connection.closed and connection.committed for connection in connections))


if __name__ == "__main__":
    unittest.main()
