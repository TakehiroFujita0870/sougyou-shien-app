from __future__ import annotations

import sys
import types
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import search_runtime
from nebula.founder_graph_postgres_search import PostgresGraphSearchPort
from nebula.founder_graph_read import (
    GraphReadError,
    GraphReadNotFoundError,
    GraphReadUnavailableError,
    NodeView,
    SearchPage,
)


OWNER = "owner-runtime-test"
QUERY = "福島で小さく創業したい"
LEXICAL_QUERY = '"福島" OR "さく" OR "創業"'
EMBEDDING = {"shape": [1, 1024], "data": [[0.25] * 1024]}


class FakeCursor:
    description = (("value",),)

    def __init__(self, calls):
        self.calls = calls

    def execute(self, sql, params):
        self.calls.append((sql, dict(params)))

    def fetchall(self):
        return [("ok",)]


class FakeDatabase:
    OWNER_ID = OWNER

    def __init__(self, events=None):
        self.active = 0
        self.events = events if events is not None else []
        self.transactions = []
        self.queries = []

    def cursor_transaction(self, _env, *, write=False):
        @asynccontextmanager
        async def transaction():
            self.active += 1
            self.transactions.append(write)
            self.events.append("db-open")
            try:
                yield FakeCursor(self.queries)
            finally:
                self.active -= 1
                self.events.append("db-close")

        return transaction()


class FakeAI:
    def __init__(self, database, events, *, rerank_result=None, embedding_result=None):
        self.database = database
        self.events = events
        self.rerank_result = rerank_result or {
            "response": [{"id": 1, "score": 0.2}, {"id": 0, "score": 0.9}],
        }
        self.embedding_result = embedding_result or EMBEDDING
        self.calls = []

    async def run(self, model_id, payload):
        if self.database.active:
            raise AssertionError("AI inference ran while a database transaction was open")
        self.calls.append((model_id, payload))
        self.events.append(("ai", model_id))
        if model_id == search_runtime.MODEL_IDS["query_embedding"]:
            return self.embedding_result
        if model_id == search_runtime.MODEL_IDS["context_reranker"]:
            return self.rerank_result
        raise AssertionError("unexpected model ID")


class SearchRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.database = FakeDatabase(self.events)
        self.ai = FakeAI(self.database, self.events)
        self.env = SimpleNamespace(
            SEARCH_INFERENCE_SCOPE=search_runtime.INFERENCE_SCOPE,
            AI=self.ai,
        )
        self.page = SearchPage((), None)
        self.prepared = SimpleNamespace(
            rerank_contexts=("safe context 0", "safe context 1"),
            rerank_ids=("node-0", "node-1"),
        )
        self.prepare_calls = []
        self.finish_calls = []
        self.exact_title_view = None
        self.exact_title_calls = []

        def exact_title(port, query, *, owner_id, lexical_query):
            self.assertEqual(self.database.active, 1)
            self.exact_title_calls.append((query, owner_id, lexical_query))
            self.events.append("exact-title")
            return self.exact_title_view

        def prepare(
            port, query, *, owner_id, embedding, limit=20, cursor=None, timeout_ms=1000,
            exclude_result_ids=(), expansion_seed_ids=(),
        ):
            self.assertEqual(self.database.active, 1)
            self.assertEqual(port._query_tokenizer(query), LEXICAL_QUERY)
            self.assertEqual(port._fetch_rows("prepare", {"owner_id": owner_id}), ({"value": "ok"},))
            self.events.append("prepare")
            self.prepare_calls.append((
                query, owner_id, tuple(embedding), limit, cursor, timeout_ms,
                tuple(exclude_result_ids), tuple(expansion_seed_ids),
            ))
            return self.prepared

        def finish(port, prepared, *, rerank_scores, timeout_ms=1000):
            self.assertEqual(self.database.active, 1)
            self.assertIs(prepared, self.prepared)
            self.assertEqual(port._fetch_rows("finish", {"owner_id": OWNER}), ({"value": "ok"},))
            self.events.append("finish")
            self.finish_calls.append((prepared, rerank_scores, timeout_ms))
            return self.page

        self.exact_patch = patch.object(PostgresGraphSearchPort, "exact_title_match", new=exact_title)
        self.prepare_patch = patch.object(PostgresGraphSearchPort, "prepare_search", new=prepare)
        self.finish_patch = patch.object(PostgresGraphSearchPort, "finish_search", new=finish)
        self.exact_patch.start()
        self.prepare_patch.start()
        self.finish_patch.start()
        self.addCleanup(self.prepare_patch.stop)
        self.addCleanup(self.finish_patch.stop)
        self.addCleanup(self.exact_patch.stop)

    async def run_search(self, env=None, **kwargs):
        defaults = {
            "query": QUERY,
            "owner_id": OWNER,
            "database": self.database,
            "query_tokenizer": lambda _query: LEXICAL_QUERY,
            "input_converter": lambda value: value,
            "output_converter": lambda value: value,
        }
        defaults.update(kwargs)
        return await search_runtime.search_graph(env or self.env, **defaults)

    async def test_runs_embedding_prepare_rerank_and_finish_without_open_transactions_during_ai(self):
        tokenizer_calls = []

        def tokenizer(query):
            tokenizer_calls.append(query)
            return LEXICAL_QUERY

        result = await self.run_search(query=f" {QUERY} ", query_tokenizer=tokenizer)

        self.assertIs(result, self.page)
        self.assertEqual(tokenizer_calls, [QUERY, QUERY])
        self.assertEqual([write for write in self.database.transactions], [False, False])
        self.assertEqual(self.events, [
            ("ai", search_runtime.MODEL_IDS["query_embedding"]),
            "db-open", "exact-title", "prepare", "db-close",
            ("ai", search_runtime.MODEL_IDS["context_reranker"]),
            "db-open", "finish", "db-close",
        ])
        self.assertEqual(self.ai.calls[0][1], {"text": [QUERY]})
        self.assertEqual(self.ai.calls[1][1], {
            "query": QUERY,
            "contexts": [{"text": "safe context 0"}, {"text": "safe context 1"}],
            "top_k": 2,
        })
        self.assertEqual(self.finish_calls[0][1], (0.9, 0.2))
        self.assertEqual(len(self.prepare_calls[0][2]), 1024)

    async def test_wrong_owner_or_invalid_basic_input_reaches_neither_ai_nor_database(self):
        with self.assertRaises(GraphReadNotFoundError):
            await self.run_search(owner_id="another-owner")
        with self.assertRaises(GraphReadError):
            await self.run_search(query="   ")
        with self.assertRaises(GraphReadError):
            await self.run_search(limit=True)

        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.database.transactions, [])

    async def test_missing_or_different_inference_scope_fails_before_ai_and_database(self):
        for scope in (None, "all-records-v1", ""):
            with self.subTest(scope=scope):
                disabled_env = SimpleNamespace(AI=self.ai)
                if scope is not None:
                    disabled_env.SEARCH_INFERENCE_SCOPE = scope
                with self.assertRaises(GraphReadUnavailableError):
                    await self.run_search(disabled_env)
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.database.transactions, [])

    async def test_unbounded_tokenizer_result_fails_before_ai_or_database(self):
        with self.assertRaises(GraphReadError):
            await self.run_search(query_tokenizer=lambda _query: "x" * 8193)
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.database.transactions, [])

    async def test_invalid_embedding_response_fails_before_database_read(self):
        self.ai.embedding_result = {"shape": [1, 2], "data": [[0.1, 0.2]]}
        with self.assertRaises(GraphReadUnavailableError):
            await self.run_search()
        self.assertEqual(len(self.ai.calls), 1)
        self.assertEqual(self.database.transactions, [])

    async def test_nonfinite_embedding_fails_before_database_read(self):
        self.ai.embedding_result = {"shape": [1, 1024], "data": [[float("inf")] * 1024]}
        with self.assertRaises(GraphReadUnavailableError):
            await self.run_search()
        self.assertEqual(len(self.ai.calls), 1)
        self.assertEqual(self.database.transactions, [])

    async def test_incomplete_duplicate_mistyped_or_nonfinite_rerank_results_fail_closed(self):
        invalid_results = (
            {"response": [{"id": 0, "score": 0.9}]},
            {"response": [{"id": 0, "score": 0.9}, {"id": 0, "score": 0.2}]},
            {"response": [{"id": True, "score": 0.9}, {"id": 1, "score": 0.2}]},
            {"response": [{"id": 0, "score": 0.9}, {"id": 2, "score": 0.2}]},
            {"response": [{"score": 0.9}, {"id": 1, "score": 0.2}]},
            {"response": [{"id": 0, "score": 0.9}, {"id": 1}]},
            {"response": [{"id": 0, "score": 0.9}, {"id": 1, "score": "0.2"}]},
            {"response": [{"id": 0, "score": 0.9}, {"id": 1, "score": True}]},
            {"response": [{"id": 0, "score": 0.9}, {"id": 1, "score": float("nan")}]},
            {"response": [{"id": 0, "score": 0.9}, {"id": 1, "score": 10 ** 10000}]},
        )
        for case_index, response in enumerate(invalid_results):
            with self.subTest(case=case_index):
                self.ai.calls.clear()
                self.database.transactions.clear()
                self.ai.rerank_result = response
                with self.assertRaises(GraphReadUnavailableError):
                    await self.run_search()
                self.assertEqual(len(self.ai.calls), 2)
                self.assertEqual(self.database.transactions, [False])

    async def test_more_than_forty_rerank_contexts_never_reaches_ai(self):
        self.prepared.rerank_contexts = tuple(f"context {index}" for index in range(41))
        self.prepared.rerank_ids = tuple(f"node-{index}" for index in range(41))
        with self.assertRaises(GraphReadUnavailableError):
            await self.run_search()
        self.assertEqual(len(self.ai.calls), 1)
        self.assertEqual(self.database.transactions, [False])

    async def test_unique_exact_title_returns_canonical_hit_without_rerank_or_graph_expansion(self):
        self.exact_title_view = NodeView(
            "fresh-idea", "idea", OWNER, QUERY, "Synthetic title summary", "active", 1,
            {"egress_policy": "shareable", "title": QUERY},
        )

        result = await self.run_search(query=QUERY)

        self.assertIsInstance(result, SearchPage)
        self.assertEqual([hit.node.id for hit in result.hits], ["fresh-idea"])
        self.assertEqual(result.hits[0].path, ())
        self.assertEqual(result.next_cursor, "1")
        self.assertEqual(len(self.ai.calls), 1)
        self.assertEqual(self.ai.calls[0][0], search_runtime.MODEL_IDS["query_embedding"])
        self.assertEqual(self.database.transactions, [False])
        self.assertEqual(self.events, [
            ("ai", search_runtime.MODEL_IDS["query_embedding"]),
            "db-open", "exact-title", "db-close",
        ])

    async def test_exact_title_continuation_uses_hybrid_page_without_repeating_exact_hit(self):
        self.exact_title_view = NodeView(
            "fresh-idea", "idea", OWNER, QUERY, "Synthetic title summary", "active", 1,
            {"egress_policy": "shareable", "title": QUERY},
        )
        self.page = SearchPage((), "3")
        projected_pages = []

        result = await self.run_search(
            query=QUERY, cursor="1",
            result_projector=lambda page, _fetch_rows: projected_pages.append(page) or page,
        )

        self.assertIs(result, projected_pages[0])
        self.assertEqual(result.next_cursor, "4")
        self.assertEqual(self.prepare_calls[0][4], "0")
        self.assertEqual(self.prepare_calls[0][6], ("fresh-idea",))
        self.assertEqual(self.prepare_calls[0][7], ("fresh-idea",))
        self.assertEqual(len(self.ai.calls), 2)

    async def test_forty_rerank_contexts_are_all_sent_and_all_scores_are_kept(self):
        self.prepared.rerank_contexts = tuple(f"context {index}" for index in range(40))
        self.prepared.rerank_ids = tuple(f"node-{index}" for index in range(40))
        self.ai.rerank_result = {
            "response": [{"id": index, "score": float(index)} for index in reversed(range(40))],
        }

        await self.run_search()

        payload = self.ai.calls[1][1]
        self.assertEqual(payload["top_k"], 40)
        self.assertEqual(len(payload["contexts"]), 40)
        self.assertEqual(self.finish_calls[0][1], tuple(float(index) for index in range(40)))

    async def test_empty_context_skips_reranker_but_runs_finish_in_a_new_read_transaction(self):
        self.prepared.rerank_contexts = ()
        self.prepared.rerank_ids = ()
        result = await self.run_search()
        self.assertIs(result, self.page)
        self.assertEqual(len(self.ai.calls), 1)
        self.assertEqual(self.database.transactions, [False, False])
        self.assertIsNone(self.finish_calls[0][1])

    def test_pyodide_conversion_boundary_uses_plain_js_objects_and_materializes_results(self):
        js_module = types.ModuleType("js")
        js_module.Object = SimpleNamespace(fromEntries=lambda pairs: dict(pairs))
        pyodide_module = types.ModuleType("pyodide")
        ffi_module = types.ModuleType("pyodide.ffi")
        calls = []

        def to_js(value, *, dict_converter):
            calls.append((value, dict_converter))
            return dict_converter(value.items())

        ffi_module.to_js = to_js
        pyodide_module.ffi = ffi_module
        with patch.dict(sys.modules, {"js": js_module, "pyodide": pyodide_module, "pyodide.ffi": ffi_module}):
            payload = search_runtime._pyodide_to_javascript({"query": "private query"})

        self.assertEqual(payload, {"query": "private query"})
        self.assertEqual(calls[0][0], {"query": "private query"})

        class JsResult:
            def __init__(self):
                self.converted = False
                self.destroyed = False

            def to_py(self):
                self.converted = True
                return {"ok": True}

            def destroy(self):
                self.destroyed = True

        js_result = JsResult()
        self.assertEqual(search_runtime._javascript_to_python(js_result), {"ok": True})
        self.assertTrue(js_result.converted)
        self.assertTrue(js_result.destroyed)


if __name__ == "__main__":
    unittest.main()
