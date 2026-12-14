from contextlib import asynccontextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import search_mcp_runtime
import search_runtime
from nebula.founder_graph import RelationType
from nebula.founder_graph_mcp import McpReadError
from nebula.founder_graph_read import (
    GraphReadNotFoundError,
    GraphReadUnavailableError,
    NodeView,
    RelationPathStep,
    SearchHit,
    SearchPage,
)


OWNER = "owner-search-mcp-test"
QUERY = "福島で小さく創業したい"
EMBEDDING = {"shape": [1, 1024], "data": [[0.25] * 1024]}


class FakeCursor:
    description = None

    def execute(self, _sql, _params=None):
        raise AssertionError("the search fixture should not execute SQL")

    def fetchall(self):
        raise AssertionError("the search fixture should not fetch SQL rows")


class FakeDatabase:
    OWNER_ID = OWNER

    def __init__(self):
        self.active = 0
        self.transactions = []
        self.events = []

    def cursor_transaction(self, _env, *, write=False):
        @asynccontextmanager
        async def transaction():
            self.active += 1
            self.transactions.append(write)
            self.events.append(("db-open", write))
            try:
                yield FakeCursor()
            finally:
                self.active -= 1
                self.events.append(("db-close", write))

        return transaction()


class FakeAI:
    def __init__(self, database):
        self.database = database
        self.calls = []

    async def run(self, model_id, _payload):
        if self.database.active:
            raise AssertionError("AI ran with a database transaction open")
        self.calls.append(model_id)
        if model_id == search_runtime.MODEL_IDS["query_embedding"]:
            return EMBEDDING
        if model_id == search_runtime.MODEL_IDS["context_reranker"]:
            return {"response": [{"id": 0, "score": 0.9}]}
        raise AssertionError("unexpected model")


class SearchMcpRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.database = FakeDatabase()
        self.ai = FakeAI(self.database)
        self.env = SimpleNamespace(
            SEARCH_INFERENCE_SCOPE=search_runtime.INFERENCE_SCOPE,
            AI=self.ai,
        )
        self.source = NodeView(
            "person-1", "person", OWNER, "Person", "Person", "active", 1,
            {"egress_policy": "shareable", "name": "Person"},
        )
        self.target = NodeView(
            "asset-1", "asset", OWNER, "Asset title", "Asset snippet", "active", 1,
            {
                "egress_policy": "shareable",
                "title": "Asset title",
                "private_note": "must not appear",
            },
        )
        self.evidence = NodeView(
            "evidence-1", "evidence", OWNER, "Evidence", "Evidence", "active", 1,
            {"egress_policy": "shareable", "polarity": "supports"},
        )
        step = RelationPathStep(
            from_id=self.source.id,
            to_id=self.target.id,
            source_id=self.source.id,
            predicate=RelationType.WORKS_AT.value,
            target_id=self.target.id,
            traversal_direction="outgoing",
            evidence_ids=(self.evidence.id,),
            basis="external_evidence",
            status="confirmed",
            confidence=0.8,
            valid_from="2026-12-01T00:00:00+00:00",
            relation_assertion_id="relation-assertion-1",
        )
        self.page = SearchPage((SearchHit(
            self.target,
            0.75,
            (self.source.id, RelationType.WORKS_AT.value, self.target.id),
            (self.evidence.id,),
            (step,),
        ),), "20")
        self.prepared = SimpleNamespace(
            rerank_contexts=("safe current context",),
            rerank_ids=(self.target.id,),
        )

    async def _search_graph(self, env, **kwargs):
        return await search_runtime.search_graph(
            env,
            query_tokenizer=lambda _query: '"福島"',
            input_converter=lambda value: value,
            output_converter=lambda value: value,
            **kwargs,
        )

    async def test_canonical_mcp_projection_runs_inside_final_read_transaction(self):
        events = self.database.events
        read_fetches = []
        reader_construction_activity = []

        class ReadPort:
            def __init__(inner, fetch_rows, *, owner_id):
                self.assertTrue(callable(fetch_rows))
                self.assertEqual(owner_id, OWNER)
                reader_construction_activity.append(self.database.active)

            def fetch(inner, node_id, *, owner_id):
                self.assertEqual(owner_id, OWNER)
                self.assertEqual(self.database.active, 1)
                read_fetches.append(node_id)
                return {
                    self.source.id: self.source,
                    self.target.id: self.target,
                    self.evidence.id: self.evidence,
                }[node_id]

        class BriefReader:
            def __init__(inner, fetch_rows, *, owner_id):
                self.assertTrue(callable(fetch_rows))
                self.assertEqual(owner_id, OWNER)
                reader_construction_activity.append(self.database.active)

            def fetch_idea_brief(inner, idea_id, *, owner_id):
                self.assertEqual(owner_id, OWNER)
                self.assertEqual(self.database.active, 1)
                return {"idea_id": idea_id}

        def prepare_search(_port, _query, *, owner_id, embedding, **_kwargs):
            self.assertEqual(self.database.active, 1)
            self.assertEqual(owner_id, OWNER)
            self.assertEqual(len(embedding), 1024)
            events.append("prepare")
            return self.prepared

        def finish_search(_port, prepared, *, rerank_scores, **_kwargs):
            self.assertEqual(self.database.active, 1)
            self.assertIs(prepared, self.prepared)
            self.assertEqual(rerank_scores, (0.9,))
            events.append("finish")
            return self.page

        with patch.object(search_mcp_runtime, "PostgresGraphReadPort", ReadPort), patch.object(
            search_mcp_runtime, "PostgresGraphBriefReadService", BriefReader,
        ), patch.object(search_runtime.PostgresGraphSearchPort, "prepare_search", new=prepare_search), patch.object(
            search_runtime.PostgresGraphSearchPort, "finish_search", new=finish_search,
        ), patch.object(
            search_runtime.PostgresGraphSearchPort, "exact_title_match", return_value=None,
        ):
            result = await search_mcp_runtime.search_mcp(
                self.env,
                {"query": QUERY, "limit": 20},
                owner_id=OWNER,
                database=self.database,
                search_graph_runner=self._search_graph,
            )

        self.assertEqual(self.database.transactions, [False, False])
        self.assertEqual(self.database.active, 0)
        self.assertEqual(reader_construction_activity, [0, 0, 1, 1])
        self.assertIn(self.source.id, read_fetches)
        self.assertIn(self.target.id, read_fetches)
        self.assertIn(self.evidence.id, read_fetches)
        self.assertEqual(events, [
            ("db-open", False), "prepare", ("db-close", False),
            ("db-open", False), "finish", ("db-close", False),
        ])
        self.assertEqual(len(self.ai.calls), 2)
        projected = result["results"][0]
        self.assertEqual(projected["relation_path"], [
            self.source.id, RelationType.WORKS_AT.value, self.target.id,
        ])
        self.assertEqual(projected["evidence_ids"], [self.evidence.id])
        self.assertEqual(
            projected["semantic_relation_path"][0]["evidence_ids"],
            [self.evidence.id],
        )
        self.assertNotIn("private_note", projected["fields"])
        self.assertEqual(result["next_cursor"], "20")

    async def test_cloud_page_limit_and_cursor_are_forwarded_together(self):
        calls = []

        async def runner(_env, *, limit, cursor, **_kwargs):
            calls.append((limit, cursor))
            return {"results": [], "next_cursor": None}

        for args in ({}, {"limit": 20, "cursor": "3"}, {"limit": 1}):
            await search_mcp_runtime.search_mcp(
                self.env, {"query": QUERY, **args}, owner_id=OWNER,
                database=self.database, search_graph_runner=runner,
            )
        self.assertEqual(calls, [(3, None), (3, "3"), (1, None)])

    async def test_invalid_owner_payload_or_scope_fails_before_ai_and_database(self):
        calls = []

        async def runner(*_args, **_kwargs):
            calls.append(True)
            raise AssertionError("search runner must not be called")

        with self.assertRaises(GraphReadNotFoundError):
            await search_mcp_runtime.search_mcp(
                self.env, {"query": QUERY}, owner_id="other-owner",
                database=self.database, search_graph_runner=runner,
            )
        with self.assertRaises(McpReadError):
            await search_mcp_runtime.search_mcp(
                self.env, {"query": QUERY, "unexpected": True}, owner_id=OWNER,
                database=self.database, search_graph_runner=runner,
            )
        with self.assertRaises(McpReadError):
            await search_mcp_runtime.search_mcp(
                self.env, {"query": QUERY, "limit": 21}, owner_id=OWNER,
                database=self.database, search_graph_runner=runner,
            )
        disabled_env = SimpleNamespace(AI=self.ai)
        with self.assertRaises(GraphReadUnavailableError):
            await search_mcp_runtime.search_mcp(
                disabled_env, {"query": QUERY}, owner_id=OWNER,
                database=self.database, search_graph_runner=runner,
            )

        self.assertEqual(calls, [])
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.database.transactions, [])


if __name__ == "__main__":
    unittest.main()
