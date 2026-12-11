import json
from contextlib import asynccontextmanager
import unittest
from unittest.mock import patch

import database
import mcp_routes
from nebula.founder_graph import AssetKind
from nebula.founder_graph_read import NodeView
from nebula.founder_graph_write import IdempotencyConflictError, WriteReceipt
from nebula.founder_graph_postgres_asset_write import PostgresAssetWriteService
from nebula.founder_graph_postgres_capture_write import PostgresCaptureWriteService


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


class FakeCursor:
    description = None

    def __init__(self):
        self.executed = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchall(self):
        return []


class MpcRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cursor = FakeCursor()
        self.transactions = []

        @asynccontextmanager
        async def transaction(_env, *, write=False):
            self.transactions.append(write)
            yield self.cursor

        self.transaction_patch = patch.object(database, "cursor_transaction", transaction)
        self.transaction_patch.start()

    def tearDown(self):
        self.transaction_patch.stop()

    def request(self, method, path, body=None, *, owner=OWNER, content_type="application/json", headers=None):
        values = {"x-local-owner-id": owner}
        if content_type is not None:
            values["content-type"] = content_type
        if headers:
            values.update({key.lower(): value for key, value in headers.items()})
        return FakeRequest(method, path, body, values)

    async def test_catalog_uses_canonical_surface_definitions_and_only_supported_tools(self):
        result = await mcp_routes.route_mcp_request(self.request("GET", "/v1/founder-graph/mcp/tools"), object())
        self.assertEqual([item["name"] for item in result.body["read"]], ["fetch", "fetch_idea_brief"])
        self.assertEqual([item["name"] for item in result.body["write"]], ["capture_idea", "capture_source", "capture_asset"])
        self.assertEqual(self.transactions, [])

    async def test_catalog_requires_owner_and_correct_method_before_database(self):
        forbidden = await mcp_routes.route_mcp_request(self.request(
            "GET", "/v1/founder-graph/mcp/tools", owner="another-owner",
        ), object())
        method = await mcp_routes.route_mcp_request(self.request(
            "POST", "/v1/founder-graph/mcp/tools",
        ), object())
        self.assertEqual((forbidden.status, forbidden.body), (403, {"code": "forbidden"}))
        self.assertEqual((method.status, method.body), (405, {"code": "method_not_allowed"}))
        self.assertEqual(self.transactions, [])

    async def test_capture_tools_use_existing_surface_and_one_shared_write_cursor(self):
        adapters = []

        class AssetWriter:
            owner_id = OWNER

            def __init__(self, cursor, owner_id):
                adapters.append(("asset", cursor, owner_id))

            def put_node(self, node, *, idempotency_key, operation="put_node", **_kwargs):
                return WriteReceipt(operation, node.id, "asset", 1, idempotency_key)

        class CaptureWriter:
            owner_id = OWNER

            def __init__(self, cursor, owner_id):
                adapters.append(("capture", cursor, owner_id))

            def capture_idea(self, idea, _source, _revision, *, idempotency_key, **_kwargs):
                return WriteReceipt("capture_idea", idea.id, "idea", 0, idempotency_key)

            def capture_source(self, source, _revision, *, idempotency_key, **_kwargs):
                return WriteReceipt("capture_source", source.id, "source", 1, idempotency_key)

        with (
            patch.object(mcp_routes, "PostgresAssetWriteService", AssetWriter),
            patch.object(mcp_routes, "PostgresCaptureWriteService", CaptureWriter),
        ):
            cases = (
                ("capture_asset", {"name": "Synthetic", "kind": AssetKind.KNOWLEDGE.value, "idempotency_key": "asset-1"}, "asset"),
                ("capture_idea", {"title": "Synthetic idea", "idempotency_key": "idea-1"}, "idea"),
                ("capture_source", {"url": "https://example.invalid/source", "title": "Synthetic source", "summary": "Owner summary", "idempotency_key": "source-1"}, "source"),
            )
            for tool_name, payload, target_type in cases:
                result = await mcp_routes.route_mcp_request(self.request(
                    "POST", f"/v1/founder-graph/mcp/write/{tool_name}", payload,
                ), object())
                self.assertEqual(result.status, 200)
                self.assertEqual(result.body["target_type"], target_type)
                self.assertFalse(result.body["replayed"])

        self.assertEqual(self.transactions, [True, True, True])
        self.assertEqual(len(adapters), 6)
        self.assertTrue(all(cursor is self.cursor and owner == OWNER for _, cursor, owner in adapters))

    async def test_capture_routes_call_the_actual_postgres_adapter_methods(self):
        asset_receipt = WriteReceipt("capture_asset", "asset-real-interface", "asset", 1, "asset-interface")
        idea_receipt = WriteReceipt("capture_idea", "idea-real-interface", "idea", 0, "idea-interface")
        source_receipt = WriteReceipt("capture_source", "source-real-interface", "source", 1, "source-interface")
        with (
            patch.object(PostgresAssetWriteService, "put_node", autospec=True, return_value=asset_receipt) as put_node,
            patch.object(PostgresCaptureWriteService, "capture_idea", autospec=True, return_value=idea_receipt) as capture_idea,
            patch.object(PostgresCaptureWriteService, "capture_source", autospec=True, return_value=source_receipt) as capture_source,
        ):
            calls = (
                ("capture_asset", {"name": "Synthetic", "kind": AssetKind.KNOWLEDGE.value, "idempotency_key": "asset-interface"}, asset_receipt, put_node),
                ("capture_idea", {"title": "Synthetic idea", "idempotency_key": "idea-interface"}, idea_receipt, capture_idea),
                ("capture_source", {"url": "https://example.invalid/source", "title": "Synthetic source", "summary": "Owner summary", "idempotency_key": "source-interface"}, source_receipt, capture_source),
            )
            for tool_name, payload, receipt, method in calls:
                result = await mcp_routes.route_mcp_request(self.request(
                    "POST", f"/v1/founder-graph/mcp/write/{tool_name}", payload,
                ), object())
                self.assertEqual(result.status, 200)
                self.assertEqual(result.body["operation"], receipt.operation)
                self.assertIsInstance(method.call_args.args[0], (
                    PostgresAssetWriteService if tool_name == "capture_asset" else PostgresCaptureWriteService
                ))
        self.assertEqual(self.transactions, [True, True, True])
        self.assertEqual(put_node.call_count, 1)
        self.assertEqual(capture_idea.call_count, 1)
        self.assertEqual(capture_source.call_count, 1)

    async def test_general_mcp_accepts_large_canonical_capture_and_rejects_over_limit_before_database(self):
        receipt = WriteReceipt("capture_idea", "idea-large", "idea", 0, "large-idea")
        with patch.object(PostgresCaptureWriteService, "capture_idea", autospec=True, return_value=receipt):
            accepted = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/capture_idea",
                {"title": "Synthetic", "source_text": "x" * 40_000, "idempotency_key": "large-idea"},
            ), object())
        self.assertEqual(accepted.status, 200)
        self.assertEqual(self.transactions, [True])

        oversized = FakeRequest(
            "POST", "/v1/founder-graph/mcp/write/capture_idea",
            b" " * (mcp_routes.MAX_MCP_HTTP_BODY_BYTES + 1),
            {"x-local-owner-id": OWNER, "content-type": "application/json",
             "content-length": str(mcp_routes.MAX_MCP_HTTP_BODY_BYTES + 1)},
        )
        rejected = await mcp_routes.route_mcp_request(oversized, object())
        self.assertEqual((rejected.status, rejected.body), (400, {"code": "invalid_request"}))
        self.assertEqual(oversized.bytes_read, 0)
        self.assertEqual(self.transactions, [True])

    async def test_fetch_and_brief_use_one_repeatable_read_cursor_through_existing_surfaces(self):
        seen = []

        class Fetcher:
            def __init__(self, fetch_rows, *, owner_id):
                seen.append(("fetcher", fetch_rows, owner_id))

            def fetch(self, node_id, *, owner_id):
                return NodeView(
                    id=node_id, node_type="idea", owner_id=owner_id, title="Safe title",
                    snippet="Safe summary", status="active", revision=0,
                    fields={"title": "Safe title", "summary": "Safe summary", "egress_policy": "shareable"},
                )

        class BriefReader:
            def __init__(self, fetch_rows, *, owner_id):
                seen.append(("brief", fetch_rows, owner_id))

            def fetch_idea_brief(self, idea_id, *, owner_id):
                return {
                    "brief_id": "brief-safe", "idea_id": idea_id, "origin": None,
                    "sections": [{"index": i, "content": f"section {i}", "evidence_ids": []} for i in range(8)],
                    "brief_citations": [[] for _ in range(8)], "report_markdown": None,
                }

        with (
            patch.object(mcp_routes, "PostgresGraphReadPort", Fetcher),
            patch.object(mcp_routes, "PostgresGraphBriefReadService", BriefReader),
        ):
            fetched = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/read/fetch", {"id": "idea-safe"},
            ), object())
            brief = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/read/fetch_idea_brief", {"idea_id": "idea-safe"},
            ), object())

        self.assertEqual(fetched.status, 200)
        self.assertEqual(fetched.body["id"], "idea-safe")
        self.assertEqual(brief.status, 200)
        self.assertEqual(brief.body["brief_id"], "brief-safe")
        self.assertEqual(self.transactions, [False, False])
        self.assertEqual([name for name, _, _ in seen], ["fetcher", "brief", "fetcher", "brief"])
        self.assertTrue(all(owner == OWNER for _, _, owner in seen))

    async def test_rejects_other_owners_bad_json_unknown_fields_and_unimplemented_tools_pretransaction(self):
        requests = (
            self.request("POST", "/v1/founder-graph/mcp/write/capture_idea", {"title": "x", "idempotency_key": "k"}, owner="other"),
            self.request("POST", "/v1/founder-graph/mcp/write/capture_idea", b"{", headers={}),
            self.request("POST", "/v1/founder-graph/mcp/write/capture_idea", {"title": "x", "idempotency_key": "k", "private": "no"}),
            self.request("POST", "/v1/founder-graph/mcp/write/capture_person", {"name": "not exposed", "idempotency_key": "k"}),
        )
        results = [await mcp_routes.route_mcp_request(request, object()) for request in requests]
        self.assertEqual([item.status for item in results], [403, 400, 400, 404])
        self.assertEqual(self.transactions, [])

    async def test_unhandled_paths_and_non_mcp_paths_are_distinguished(self):
        unsupported = await mcp_routes.route_mcp_request(self.request(
            "POST", "/v1/founder-graph/mcp/write/capture_person", {},
        ), object())
        unrelated = await mcp_routes.route_mcp_request(self.request("GET", "/home"), object())
        self.assertEqual(unsupported.status, 404)
        self.assertIsNone(unrelated)

    async def test_backend_diagnostics_are_never_returned(self):
        @asynccontextmanager
        async def failed(_env, *, write=False):
            raise RuntimeError("private payload diagnostic")
            yield None

        with patch.object(database, "cursor_transaction", failed):
            result = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/capture_asset",
                {"name": "Synthetic", "kind": AssetKind.KNOWLEDGE.value, "idempotency_key": "asset-safe-error"},
            ), object())
        self.assertEqual((result.status, result.body), (503, {"code": "unavailable"}))
        self.assertNotIn("private", json.dumps(result.body))

    async def test_canonical_write_validation_and_idempotency_conflicts_keep_client_error_status(self):
        payload = {"url": "not-an-absolute-url", "title": "Synthetic", "summary": "Synthetic source", "idempotency_key": "status-test"}
        invalid = await mcp_routes.route_mcp_request(self.request(
            "POST", "/v1/founder-graph/mcp/write/capture_source", payload,
        ), object())
        self.assertEqual((invalid.status, invalid.body), (400, {"code": "invalid_request"}))
        payload["url"] = "https://example.invalid/source"
        with patch.object(PostgresCaptureWriteService, "capture_source", autospec=True, side_effect=IdempotencyConflictError("private conflict detail")):
            conflict = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/capture_source", payload,
            ), object())
        self.assertEqual((conflict.status, conflict.body), (409, {"code": "conflict"}))

    async def test_failed_commit_never_returns_a_success_receipt(self):
        @asynccontextmanager
        async def commit_failed(_env, *, write=False):
            self.assertTrue(write)
            yield self.cursor
            raise database.DatabaseUnavailable()

        receipt = WriteReceipt("capture_asset", "asset-uncommitted", "asset", 1, "uncommitted")
        with (
            patch.object(database, "cursor_transaction", commit_failed),
            patch.object(PostgresAssetWriteService, "put_node", autospec=True, return_value=receipt),
        ):
            result = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/capture_asset",
                {"name": "Synthetic", "kind": AssetKind.KNOWLEDGE.value, "idempotency_key": "uncommitted"},
            ), object())
        self.assertEqual((result.status, result.body), (503, {"code": "unavailable"}))
        self.assertNotIn("target_id", result.body)


if __name__ == "__main__":
    unittest.main()
