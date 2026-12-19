import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import database
import index_runtime
import mcp_routes
from nebula.founder_graph import AssetKind, EgressPolicy, Idea
from nebula.founder_graph_read import GraphReadTimeoutError, NodeView
from nebula.founder_graph_write import IdempotencyConflictError, RevisionConflictError, WriteReceipt
from nebula.founder_graph_postgres_asset_write import PostgresAssetWriteService
from nebula.founder_graph_postgres_capture_write import PostgresCaptureWriteService
from nebula.founder_graph_postgres_citation_write import PostgresCitationWriteService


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


class BriefState:
    def __init__(self):
        self.idea = Idea(
            owner_id=OWNER, id="idea-route", title="Synthetic route Idea",
            egress_policy=EgressPolicy.LOCAL_ONLY,
        )
        self.briefs = {}
        self.receipts = {}
        self.save_calls = []
        self.adapters = []

    def writer(self, cursor, owner_id):
        writer = BriefWriter(self, cursor, owner_id)
        self.adapters.append(writer)
        return writer


class BriefWriter:
    def __init__(self, state, cursor, owner_id):
        self.state = state
        self.cursor = cursor
        self.owner_id = owner_id

    def get_write_receipt(self, key, *, operation=None):
        receipt = self.state.receipts.get(key)
        if receipt is not None and operation is not None and receipt.operation != operation:
            raise IdempotencyConflictError("operation mismatch")
        return receipt

    def get_node(self, node_id):
        return self.state.idea if node_id == self.state.idea.id else None

    def get_idea_brief(self, brief_id):
        return self.state.briefs.get(brief_id)

    def get(self, brief_id):
        return self.state.briefs.get(brief_id)

    def get_latest_idea_brief(self, root_id):
        history = [brief for brief in self.state.briefs.values() if brief.idea_lineage_root_id == root_id]
        return max(history, key=lambda brief: brief.revision) if history else None

    def latest(self, root_id):
        return self.get_latest_idea_brief(root_id)

    def save(self, brief, *, expected_latest_revision, idempotency_key, actor="local-owner"):
        latest = self.get_latest_idea_brief(brief.idea_lineage_root_id)
        actual = None if latest is None else latest.revision
        if actual != expected_latest_revision:
            raise RevisionConflictError("brief revision conflict")
        receipt = WriteReceipt(
            "save_idea_brief", brief.id, "idea_brief_version", brief.revision, idempotency_key,
        )
        self.state.save_calls.append((brief, expected_latest_revision, idempotency_key, actor))
        self.state.briefs[brief.id] = brief
        self.state.receipts[idempotency_key] = receipt
        return receipt


class MpcRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cursor = FakeCursor()
        self.transactions = []
        self.committed = 0
        self.brief_state = BriefState()

        @asynccontextmanager
        async def transaction(_env, *, write=False):
            self.transactions.append(write)
            yield self.cursor
            self.committed += 1

        self.transaction_patch = patch.object(database, "cursor_transaction", transaction)
        self.transaction_patch.start()
        async def no_processing(_env, receipt, _manifest):
            return receipt
        self.processing_patch = patch.object(mcp_routes, "process_saved_brief", side_effect=no_processing)
        self.processing_patch.start()

    def tearDown(self):
        self.processing_patch.stop()
        self.transaction_patch.stop()

    def request(self, method, path, body=None, *, owner=OWNER, content_type="application/json", headers=None):
        values = {"x-local-owner-id": owner}
        if content_type is not None:
            values["content-type"] = content_type
        if headers:
            values.update({key.lower(): value for key, value in headers.items()})
        return FakeRequest(method, path, body, values)

    @staticmethod
    def brief_payload(key="brief-route", expected=0):
        return {
            "idea_id": "idea-route",
            "expected_revision": expected,
            "sections": [{"index": 0, "content": "Synthetic brief content"}],
            "idempotency_key": key,
        }

    async def test_catalog_uses_canonical_surface_definitions_and_only_supported_tools(self):
        result = await mcp_routes.route_mcp_request(self.request("GET", "/v1/founder-graph/mcp/tools"), object())
        self.assertEqual([item["name"] for item in result.body["read"]], [
            "search", "fetch", "fetch_idea_brief", "audit_graph", "propose_graph_cleanup",
        ])
        self.assertEqual([item["name"] for item in result.body["write"]], [
            "capture_idea", "capture_source", "capture_asset", "append_claim", "capture_evidence", "save_idea_brief", "append_research_finding", "apply_graph_cleanup",
        ])
        normal_brief = next(item for item in result.body["write"] if item["name"] == "save_idea_brief")
        self.assertIn("relation_candidate_manifest", normal_brief["inputSchema"]["properties"])
        for item in result.body["write"]:
            if item["name"] in mcp_routes._WRITE_TOOLS:
                output_schema = item.get("outputSchema")
                if output_schema is not None and output_schema.get("additionalProperties") is False:
                    self.assertIn("search_indexing", output_schema.get("properties", {}))
        unsupported = {
            "save_researched_idea_brief", "create_research_campaign", "approve_research_campaign",
            "record_research_run", "submit_relation_candidates",
        }
        self.assertFalse(unsupported.intersection({item["name"] for item in result.body["write"]}))
        self.assertEqual(self.transactions, [])

    async def test_normal_brief_save_uses_canonical_surface_and_shared_writer_transaction(self):
        constructed = []

        def writer_factory(cursor, owner_id):
            writer = self.brief_state.writer(cursor, owner_id)
            constructed.append((cursor, owner_id))
            return writer

        with patch.object(mcp_routes, "PostgresIdeaBriefWriteService", side_effect=writer_factory):
            result = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/save_idea_brief", self.brief_payload(),
            ), object())

        self.assertEqual(result.status, 200)
        self.assertEqual(result.body["operation"], "save_idea_brief")
        self.assertEqual(result.body["target_type"], "idea_brief_version")
        self.assertEqual(result.body["revision"], 1)
        self.assertFalse(result.body["replayed"])
        self.assertEqual(result.body["candidate_processing"]["state"], "pending")
        self.assertEqual(self.transactions, [True])
        self.assertEqual(constructed, [(self.cursor, OWNER)])
        self.assertEqual(len(self.brief_state.save_calls), 1)
        self.assertIs(self.brief_state.adapters[0].cursor, self.cursor)

    async def test_normal_brief_save_retry_reuses_existing_receipt_without_a_second_append(self):
        with patch.object(
            mcp_routes, "PostgresIdeaBriefWriteService", side_effect=self.brief_state.writer,
        ):
            first = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/save_idea_brief", self.brief_payload("brief-retry"),
            ), object())
            replay = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/save_idea_brief", self.brief_payload("brief-retry"),
            ), object())

        self.assertEqual(first.status, 200)
        self.assertFalse(first.body["replayed"])
        self.assertEqual(replay.status, 200)
        self.assertTrue(replay.body["replayed"])
        self.assertEqual(first.body["target_id"], replay.body["target_id"])
        self.assertEqual(len(self.brief_state.save_calls), 1)
        self.assertEqual(self.transactions, [True, True])

    async def test_brief_revision_conflict_is_returned_as_conflict_without_append(self):
        with patch.object(
            mcp_routes, "PostgresIdeaBriefWriteService", side_effect=self.brief_state.writer,
        ):
            first = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/save_idea_brief", self.brief_payload("brief-v1"),
            ), object())
            stale = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/save_idea_brief", self.brief_payload("brief-stale", expected=0),
            ), object())

        self.assertEqual(first.status, 200)
        self.assertEqual((stale.status, stale.body), (409, {"code": "conflict"}))
        self.assertEqual(len(self.brief_state.save_calls), 1)
        self.assertEqual(self.transactions, [True, True])

    async def test_research_finding_preserves_markdown_and_hyperlink_on_append_and_replay(self):
        payload = {
            "idea_id": "idea-route", "expected_revision": 0,
            "finding": "Synthetic public finding", "source_url": "https://example.com/report",
            "idempotency_key": "append-route", "egress_policy": "shareable",
        }
        with patch.object(mcp_routes, "PostgresIdeaBriefWriteService", side_effect=self.brief_state.writer):
            saved = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/append_research_finding", payload,
            ), object())
            replayed = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/append_research_finding", payload,
            ), object())
        self.assertEqual((saved.status, replayed.status), (200, 200))
        self.assertEqual(saved.body["operation"], "append_research_finding")
        self.assertTrue(replayed.body["replayed"])
        self.assertEqual(len(self.brief_state.save_calls), 1)
        brief = self.brief_state.briefs[saved.body["target_id"]]
        self.assertIn("Synthetic public finding", brief.report_markdown)
        self.assertIn("<https://example.com/report>", brief.report_markdown)

    async def test_brief_idempotency_key_conflict_does_not_append_changed_content(self):
        with patch.object(
            mcp_routes, "PostgresIdeaBriefWriteService", side_effect=self.brief_state.writer,
        ):
            first = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/save_idea_brief", self.brief_payload("brief-same-key"),
            ), object())
            changed = self.brief_payload("brief-same-key")
            changed["sections"] = [{"index": 0, "content": "Different synthetic content"}]
            conflict = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/save_idea_brief", changed,
            ), object())

        self.assertEqual(first.status, 200)
        self.assertEqual((conflict.status, conflict.body), (409, {"code": "conflict"}))
        self.assertEqual(len(self.brief_state.save_calls), 1)
        self.assertEqual(self.transactions, [True, True])

    async def test_brief_owner_and_schema_fail_before_opening_write_transaction(self):
        forbidden = await mcp_routes.route_mcp_request(self.request(
            "POST", "/v1/founder-graph/mcp/write/save_idea_brief", self.brief_payload(), owner="another-owner",
        ), object())
        missing = self.brief_payload()
        del missing["sections"]
        invalid = await mcp_routes.route_mcp_request(self.request(
            "POST", "/v1/founder-graph/mcp/write/save_idea_brief", missing,
        ), object())
        extra = await mcp_routes.route_mcp_request(self.request(
            "POST", "/v1/founder-graph/mcp/write/save_idea_brief",
            {**self.brief_payload(), "owner_id": "another-owner"},
        ), object())

        self.assertEqual((forbidden.status, forbidden.body), (403, {"code": "forbidden"}))
        self.assertEqual((invalid.status, invalid.body), (400, {"code": "invalid_request"}))
        self.assertEqual((extra.status, extra.body), (400, {"code": "invalid_request"}))
        self.assertEqual(self.transactions, [])
        self.assertEqual(self.brief_state.save_calls, [])

    async def test_candidate_processing_starts_only_after_the_brief_commit(self):
        payload = self.brief_payload("brief-with-candidates")
        payload["relation_candidate_manifest"] = {
            "version": 1, "idea_id": "idea-route", "candidates": [],
        }
        async def process(_env, receipt, manifest):
            self.assertEqual(self.committed, 1)
            self.assertIn(receipt.target_id, self.brief_state.briefs)
            self.assertEqual(manifest, payload["relation_candidate_manifest"])
            return replace(receipt, candidate_processing={"state": "succeeded", "error_code": None})

        with patch.object(mcp_routes, "PostgresIdeaBriefWriteService", side_effect=self.brief_state.writer), patch.object(
            mcp_routes, "process_saved_brief", side_effect=process,
        ):
            result = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/save_idea_brief", payload,
            ), object())

        self.assertEqual(result.status, 200)
        self.assertEqual(result.body["candidate_processing"], {"state": "succeeded", "error_code": None})
        self.assertEqual(self.transactions, [True])
        self.assertEqual(len(self.brief_state.save_calls), 1)

    async def test_nonempty_manifest_is_accepted_and_duplicate_evidence_rejected_before_save(self):
        payload = self.brief_payload("brief-nonempty-manifest")
        payload["relation_candidate_manifest"] = {"version": 1, "idea_id": "idea-route", "candidates": [{
            "source_id": "idea-route", "target_id": "asset-route", "predicate": "REUSES",
            "basis": "brief_hypothesis", "support": {"section_index": 0}, "evidence_ids": [],
        }]}
        with patch.object(mcp_routes, "PostgresIdeaBriefWriteService", side_effect=self.brief_state.writer):
            saved = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/save_idea_brief", payload,
            ), object())
        self.assertEqual(saved.status, 200)
        self.assertEqual(len(self.brief_state.save_calls), 1)
        before = len(self.transactions)
        payload["relation_candidate_manifest"]["candidates"][0]["evidence_ids"] = ["evidence-a", "evidence-a"]
        rejected = await mcp_routes.route_mcp_request(self.request(
            "POST", "/v1/founder-graph/mcp/write/save_idea_brief", payload,
        ), object())
        self.assertEqual(rejected.status, 400)
        self.assertEqual(len(self.transactions), before)

    async def test_malformed_manifest_is_rejected_before_any_write(self):
        malformed = self.brief_payload("brief-with-malformed-candidate")
        malformed["relation_candidate_manifest"] = {
            "version": 1,
            "idea_id": "idea-route",
            "candidates": [{
                "source_id": "idea-route", "target_id": "idea-route", "predicate": "supports",
                "basis": "brief_hypothesis", "support": {}, "evidence_ids": [],
            }],
        }
        rejected = await mcp_routes.route_mcp_request(self.request(
            "POST", "/v1/founder-graph/mcp/write/save_idea_brief", malformed,
        ), object())
        self.assertEqual((rejected.status, rejected.body), (400, {"code": "invalid_request"}))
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

    async def test_search_forwards_to_async_runtime_without_outer_database_transaction(self):
        page = {"results": [], "next_cursor": None}
        with patch.object(mcp_routes, "search_mcp", new_callable=AsyncMock, return_value=page) as search:
            result = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/read/search", {"query": "創業に使える経験"},
            ), object())
            self.assertEqual((result.status, result.body), (200, page))
            self.assertEqual(search.call_args.kwargs, {"owner_id": OWNER})
            self.assertEqual(self.transactions, [])
            search.reset_mock()
            rejected = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/read/search", {"query": "創業"}, owner="foreign-owner",
            ), object())
            self.assertEqual(rejected.status, 403)
            search.assert_not_awaited()

    async def test_search_timeout_is_unavailable_without_provider_or_query_details(self):
        with patch.object(mcp_routes, "search_mcp", new_callable=AsyncMock,
            side_effect=GraphReadTimeoutError("private query and database details")):
            result = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/read/search", {"query": "創業"},
            ), object())
        self.assertEqual((result.status, result.body), (503, {"code": "unavailable"}))

    async def test_admin_routes_delegate_without_outer_transaction_and_keep_delete_permission_independent(self):
        with patch.object(mcp_routes, "call_admin", new_callable=AsyncMock, return_value={"scope": "current_shareable_graph"}) as admin:
            for tool in ("audit_graph", "propose_graph_cleanup"):
                result = await mcp_routes.route_mcp_request(self.request(
                    "POST", f"/v1/founder-graph/mcp/read/{tool}", {},
                ), object())
                self.assertEqual(result.status, 200)
            admin.side_effect = mcp_routes.McpReadError("permission_denied", "private details")
            denied = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/apply_graph_cleanup",
                {"operations": [{"action": "archive", "node_id": "synthetic", "expected_revision": 0}],
                 "snapshot_id": "snapshot", "idempotency_key": "cleanup", "dry_run": False},
            ), object())
            self.assertEqual((denied.status, denied.body), (403, {"code": "forbidden"}))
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

    async def test_citation_routes_use_real_interfaces_and_keep_private_defaults(self):
        claim_receipt = WriteReceipt("append_claim", "claim-route", "claim", 1, "claim-route")
        evidence_receipt = WriteReceipt("capture_evidence", "evidence-route", "evidence", 1, "evidence-route")
        with patch.object(
            PostgresCitationWriteService, "put_node", autospec=True, return_value=claim_receipt,
        ) as claim, patch.object(
            PostgresCitationWriteService, "capture_evidence", autospec=True, return_value=evidence_receipt,
        ) as evidence:
            first = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/append_claim",
                {"text": "Synthetic owner hypothesis", "claim_type": "unconfirmed", "idempotency_key": "claim-route"},
            ), object())
            second = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/capture_evidence",
                {"claim_id": "claim-route", "content_chunk_id": "chunk-route", "idempotency_key": "evidence-route"},
            ), object())
        self.assertEqual((first.status, second.status), (200, 200))
        self.assertEqual(claim.call_args.args[1].egress_policy, EgressPolicy.LOCAL_ONLY)
        self.assertEqual(evidence.call_args.kwargs["egress_policy"], EgressPolicy.LOCAL_ONLY)
        self.assertTrue(all(isinstance(method.call_args.args[0], PostgresCitationWriteService) for method in (claim, evidence)))
        self.assertEqual(self.transactions, [True, True])

    async def test_shareable_capture_indexes_only_its_committed_receipt_id(self):
        receipt = WriteReceipt("capture_idea", "idea-canonical", "idea", 0, "idea-index")

        async def index_after_commit(_env, *, owner_id, limit, node_id):
            self.assertEqual(self.committed, 1)
            self.assertEqual((owner_id, limit, node_id), (OWNER, 1, "idea-canonical"))
            return SimpleNamespace(claimed=1, indexed=1, unchanged=0, removed=0, requeued=0, failed=0)

        with patch.object(
            PostgresCaptureWriteService, "capture_idea", autospec=True, return_value=receipt,
        ), patch.object(index_runtime, "process_index_queue", side_effect=index_after_commit) as indexer:
            result = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/capture_idea",
                {"title": "Synthetic shareable", "egress_policy": "shareable", "idempotency_key": "idea-index"},
            ), object())

        self.assertEqual(result.status, 200)
        self.assertEqual(result.body["target_id"], "idea-canonical")
        self.assertEqual(result.body["search_indexing"], {"status": "indexed"})
        indexer.assert_awaited_once()
        self.assertEqual(self.transactions, [True])

    async def test_shareable_idempotent_replay_retries_only_its_existing_queue_item(self):
        receipt = WriteReceipt("capture_idea", "idea-canonical", "idea", 0, "idea-index", replayed=True)
        async def retry_pending(_env, *, owner_id, limit, node_id):
            self.assertEqual(self.committed, 1)
            self.assertEqual((owner_id, limit, node_id), (OWNER, 1, "idea-canonical"))
            return SimpleNamespace(claimed=1, indexed=1, unchanged=0, removed=0, requeued=0, failed=0)

        with patch.object(
            PostgresCaptureWriteService, "capture_idea", autospec=True, return_value=receipt,
        ), patch.object(index_runtime, "process_index_queue", side_effect=retry_pending) as indexer:
            result = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/capture_idea",
                {"title": "Synthetic shareable", "egress_policy": "shareable", "idempotency_key": "idea-index"},
            ), object())

        self.assertEqual(result.status, 200)
        self.assertTrue(result.body["replayed"])
        self.assertEqual(result.body["search_indexing"], {"status": "indexed"})
        indexer.assert_awaited_once()
        self.assertEqual(self.transactions, [True])

    async def test_replay_with_no_claim_does_not_guess_index_state(self):
        receipt = WriteReceipt("capture_idea", "idea-canonical", "idea", 0, "idea-index", replayed=True)
        with patch.object(
            PostgresCaptureWriteService, "capture_idea", autospec=True, return_value=receipt,
        ), patch.object(
            index_runtime, "process_index_queue", new_callable=AsyncMock,
            return_value=SimpleNamespace(claimed=0, indexed=0, unchanged=0, removed=0, requeued=0, failed=0),
        ) as indexer:
            result = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/capture_idea",
                {"title": "Synthetic shareable", "egress_policy": "shareable", "idempotency_key": "idea-index"},
            ), object())

        self.assertEqual(result.status, 200)
        self.assertEqual(result.body["search_indexing"], {"status": "not_attempted"})
        indexer.assert_awaited_once()

    async def test_private_capture_skips_index_and_failed_index_keeps_saved_receipt(self):
        private_receipt = WriteReceipt("capture_source", "source-private", "source", 1, "source-private")
        with patch.object(
            PostgresCaptureWriteService, "capture_source", autospec=True, return_value=private_receipt,
        ), patch.object(index_runtime, "process_index_queue", new_callable=AsyncMock) as indexer:
            private = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/capture_source",
                {"url": "https://example.invalid/private", "title": "Private", "summary": "local", "idempotency_key": "source-private"},
            ), object())
        self.assertEqual(private.status, 200)
        self.assertEqual(private.body["search_indexing"], {"status": "not_requested"})
        indexer.assert_not_awaited()

        shareable_receipt = WriteReceipt("capture_source", "source-shareable", "source", 1, "source-shareable")
        with patch.object(
            PostgresCaptureWriteService, "capture_source", autospec=True, return_value=shareable_receipt,
        ), patch.object(
            index_runtime, "process_index_queue", new_callable=AsyncMock,
            side_effect=RuntimeError("private database and source text"),
        ) as indexer:
            saved = await mcp_routes.route_mcp_request(self.request(
                "POST", "/v1/founder-graph/mcp/write/capture_source",
                {"url": "https://example.invalid/public", "title": "Public", "summary": "shareable", "egress_policy": "shareable", "idempotency_key": "source-shareable"},
            ), object())

        self.assertEqual(saved.status, 200)
        self.assertEqual(saved.body["target_id"], "source-shareable")
        self.assertEqual(saved.body["search_indexing"], {"status": "unavailable"})
        self.assertNotIn("private database", json.dumps(saved.body))
        indexer.assert_awaited_once()
        self.assertEqual(self.transactions, [True, True])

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
