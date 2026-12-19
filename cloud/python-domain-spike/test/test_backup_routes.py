from contextlib import asynccontextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import backup_routes
import database


def request(method="POST", owner="owner-mvp", path="/backup/export"):
    return SimpleNamespace(method=method, url="https://private-worker.invalid" + path,
                           headers={"x-local-owner-id": owner})


class BackupRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_other_paths_methods_and_owners_never_read_the_database(self):
        with patch.object(database, "cursor_transaction", side_effect=AssertionError("must not read")):
            self.assertIsNone(await backup_routes.route_backup_request(request(path="/home"), object()))
            self.assertEqual((await backup_routes.route_backup_request(request(method="GET"), object())).status, 405)
            self.assertEqual((await backup_routes.route_backup_request(request(owner="other-owner"), object())).status, 403)

    async def test_export_uses_one_read_transaction_and_returns_exact_bytes_after_commit(self):
        trace = []
        class Cursor:
            description = (("frame_order",), ("frame",))
            def execute(self, sql, params):
                trace.append((sql, params))
            def fetchall(self):
                return ((0, '{"type":"header"}'), (2, '{"type":"trailer"}'))
        @asynccontextmanager
        async def transaction(_env, *, write=False):
            self.assertFalse(write)
            trace.append("open")
            yield Cursor()
            trace.append("committed")
        with patch.object(database, "cursor_transaction", transaction):
            result = await backup_routes.route_backup_request(request(), object())
        self.assertEqual(result, b'{"type":"header"}\n{"type":"trailer"}\n')
        self.assertEqual(trace[0], "open")
        self.assertEqual(trace[-1], "committed")
        self.assertEqual(len(trace), 3)

    async def test_relational_snapshot_never_reads_the_frozen_source(self):
        @asynccontextmanager
        async def transaction(_env, *, write=False):
            self.assertFalse(write)
            yield database.RelationalCursor(object())
        with patch.object(database, "cursor_transaction", transaction), patch.object(
            backup_routes, "export_snapshot", side_effect=AssertionError("legacy read")
        ), patch.object(backup_routes, "relational_snapshot", return_value=b"synthetic v2") as export:
            self.assertEqual(await backup_routes.route_backup_request(request(), object()), b"synthetic v2")
            export.assert_called_once()

    async def test_failed_commit_cannot_return_private_export_bytes(self):
        @asynccontextmanager
        async def transaction(_env, *, write=False):
            yield object()
            raise database.DatabaseUnavailable("private diagnostic")
        with patch.object(database, "cursor_transaction", transaction), patch.object(
            backup_routes, "export_snapshot", return_value=b"private synthetic bytes",
        ):
            result = await backup_routes.route_backup_request(request(), object())
        self.assertEqual((result.status, result.body), (503, {"code": "unavailable"}))
