from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch
import unittest

import admin_runtime
from nebula.founder_graph_mcp import McpReadError


class AdminRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_is_rejected_before_database_access(self):
        database = SimpleNamespace(OWNER_ID="owner-mvp", cursor_transaction=lambda *a, **kw: self.fail("unexpected DB"))
        with self.assertRaises(McpReadError) as error:
            await admin_runtime.call_admin(object(), "audit_graph", {}, owner_id="foreign", database=database)
        self.assertEqual(error.exception.code, "permission_denied")

    async def test_audit_uses_read_snapshot_and_write_operations_share_one_locked_cursor(self):
        for name in ("audit_graph", "propose_graph_cleanup", "apply_graph_cleanup"):
            with self.subTest(name=name):
                events = []
                cursor = object()
                @asynccontextmanager
                async def transaction(_env, *, write=False):
                    events.append(("begin", write))
                    yield cursor
                    events.append(("commit", write))
                database = SimpleNamespace(OWNER_ID="owner-mvp", cursor_transaction=transaction)
                class Reader:
                    def __init__(inner, callback, *, owner_id, transaction_cursor):
                        self.assertIs(transaction_cursor, cursor)
                        self.assertTrue(callable(callback))
                        inner.owner_id = owner_id
                class Writer:
                    def __init__(inner, actual_cursor, *, owner_id, reader):
                        self.assertIs(actual_cursor, cursor)
                        self.assertEqual(reader.owner_id, owner_id)
                        inner.owner_id = owner_id
                        events.append(("writer-lock", True))
                class Surface:
                    def __init__(inner, writes, reader, processor, *, allow_delete):
                        self.assertFalse(allow_delete)
                        self.assertEqual(writes.owner_id, "owner-mvp")
                        self.assertEqual(processor is None, name == "audit_graph")
                    def call(inner, tool_name, payload, *, owner_id):
                        self.assertEqual(tool_name, name)
                        self.assertEqual(owner_id, "owner-mvp")
                        events.append(("call", name))
                        return {"scope": "current_shareable_graph"}
                with patch.object(admin_runtime, "PostgresGraphAdminReadPort", Reader), patch.object(
                    admin_runtime, "PostgresGraphAdminWritePort", Writer,
                ), patch.object(admin_runtime, "GraphAdminSurface", Surface), patch.object(
                    admin_runtime, "RelationCandidateJobProcessor", return_value=object(),
                ), patch.object(admin_runtime, "PostgresFounderGraphJobStore", return_value=object()), patch.object(
                    admin_runtime, "PostgresIdeaBriefWriteService", return_value=SimpleNamespace(owner_id="owner-mvp"),
                ):
                    result = await admin_runtime.call_admin(SimpleNamespace(), name, {}, owner_id="owner-mvp", database=database)
                self.assertEqual(result, {"scope": "current_shareable_graph"})
                self.assertEqual(events[0], ("begin", name != "audit_graph"))
                self.assertEqual(events[-1], ("commit", name != "audit_graph"))
                if name != "audit_graph":
                    self.assertLess(events.index(("writer-lock", True)), events.index(("call", name)))
