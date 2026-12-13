from __future__ import annotations

import hashlib
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import patch

import index_runtime
from nebula.founder_graph_postgres_index import (
    GraphIndexInvalidRequest,
    GraphIndexUnavailable,
    IndexBackfillPage,
    IndexDocument,
    IndexLease,
    IndexPreparation,
)


OWNER = "owner-index-runtime"


def document(node_id: str, text: str) -> IndexDocument:
    return IndexDocument(
        OWNER, f"element:{node_id}", node_id, "idea", text,
        hashlib.sha256(text.encode("utf-8")).hexdigest(),
    )


class FakeCursor:
    description = None

    def __init__(self, database):
        self.database = database

    def execute(self, _sql, _params=None):
        pass

    def fetchall(self):
        return []


class FakeDatabase:
    OWNER_ID = OWNER

    def __init__(self):
        self.active = 0
        self.transactions: list[bool] = []
        self.leases: tuple[IndexLease, ...] = ()
        self.claimed_node_ids: list[str | None] = []
        self.preparations: dict[str, IndexPreparation] = {}
        self.outcomes: dict[str, str] = {}
        self.finish_calls = []
        self.fail_calls = []
        self.backfill = IndexBackfillPage(("idea-1",), None)

    def cursor_transaction(self, _env, *, write=False):
        @asynccontextmanager
        async def transaction():
            self.active += 1
            self.transactions.append(write)
            try:
                yield FakeCursor(self)
            finally:
                self.active -= 1
        return transaction()


class FakePort:
    def __init__(self, cursor, _fetch_rows, *, owner_id):
        self.database = cursor.database
        self.owner_id = owner_id

    def claim_ready(self, *, lease_token, limit, node_id=None):
        assert self.database.active == 1
        assert self.database.transactions[-1] is True
        self.database.claimed_node_ids.append(node_id)
        leases = tuple(lease for lease in self.database.leases if node_id is None or lease.node_id == node_id)
        assert len(leases) <= limit
        return leases

    def prepare_index_document(self, node_id):
        assert self.database.active == 1
        assert self.database.transactions[-1] is False
        return self.database.preparations[node_id]

    def finish_item(self, lease, *, expected, embedding):
        assert self.database.active == 1
        assert self.database.transactions[-1] is True
        self.database.finish_calls.append((lease, expected, embedding))
        return self.database.outcomes.get(lease.node_id, "indexed")

    def fail_item(self, lease, *, error_code):
        assert self.database.active == 1
        assert self.database.transactions[-1] is True
        self.database.fail_calls.append((lease.node_id, error_code))

    def backfill_page(self, *, after_node_id, limit):
        assert self.database.active == 1
        assert self.database.transactions[-1] is True
        return self.database.backfill


class FakeAI:
    def __init__(self, database, *, result=None, error=None):
        self.database = database
        self.result = result or {"shape": [1, 1024], "data": [[0.125] * 1024]}
        self.error = error
        self.calls = []

    async def run(self, model_id, payload):
        assert self.database.active == 0, "database transaction stayed open during AI inference"
        self.calls.append((model_id, payload))
        if self.error is not None:
            raise self.error
        return self.result


class IndexRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.database = FakeDatabase()
        self.ai = FakeAI(self.database)
        self.env = SimpleNamespace(SEARCH_INFERENCE_SCOPE=index_runtime.INFERENCE_SCOPE, AI=self.ai)
        self.port_patch = patch.object(index_runtime, "PostgresGraphIndexPort", FakePort)
        self.port_patch.start()
        self.addCleanup(self.port_patch.stop)

    async def test_disabled_scope_and_wrong_owner_make_no_database_or_ai_calls(self):
        disabled = SimpleNamespace(AI=self.ai)
        with self.assertRaises(GraphIndexUnavailable):
            await index_runtime.process_index_queue(disabled, owner_id=OWNER, database=self.database)
        with self.assertRaises(GraphIndexUnavailable):
            await index_runtime.queue_index_backfill_page(disabled, owner_id=OWNER, database=self.database)
        with self.assertRaises(GraphIndexInvalidRequest):
            await index_runtime.process_index_queue(self.env, owner_id="other-owner", database=self.database)
        self.assertEqual(self.database.transactions, [])
        self.assertEqual(self.ai.calls, [])

    async def test_private_unchanged_and_current_documents_use_bounded_ai_without_open_database(self):
        leases = tuple(IndexLease(OWNER, name, (str(i + 1) * 32), 1, source_generation=0)
                       for i, name in enumerate(("private", "same", "new")))
        self.database.leases = leases
        current = document("new", "A shareable current idea")
        self.database.preparations = {
            "private": IndexPreparation(None, False),
            "same": IndexPreparation(document("same", "Already indexed"), True),
            "new": IndexPreparation(current, False),
        }
        self.database.outcomes = {"private": "removed", "same": "unchanged", "new": "indexed"}

        result = await index_runtime.process_index_queue(self.env, owner_id=OWNER, limit=3, database=self.database,
            input_converter=lambda value: value, output_converter=lambda value: value)

        self.assertEqual((result.status, result.claimed, result.indexed, result.unchanged, result.removed),
                         ("ok", 3, 1, 1, 1))
        self.assertEqual(len(self.ai.calls), 1)
        self.assertEqual(self.ai.calls[0][0], index_runtime.MODEL_IDS["query_embedding"])
        self.assertEqual(self.ai.calls[0][1], {"text": ["A shareable current idea"]})
        self.assertEqual(len(self.database.finish_calls), 3)
        vector = self.database.finish_calls[-1][2]
        self.assertEqual(len(vector), 1024)
        self.assertEqual(self.database.active, 0)

    async def test_invalid_model_vector_is_a_safe_finite_retry_failure(self):
        self.database.leases = (IndexLease(OWNER, "new", "f" * 32, 1, source_generation=0),)
        self.database.preparations = {"new": IndexPreparation(document("new", "shareable text"), False)}
        self.ai.result = {"shape": [1, 2], "data": [[0.1, 0.2]]}

        result = await index_runtime.process_index_queue(self.env, owner_id=OWNER, database=self.database,
            input_converter=lambda value: value, output_converter=lambda value: value)

        self.assertEqual(result.status, "partial")
        self.assertEqual(result.failed, 1)
        self.assertEqual(self.database.fail_calls, [("new", "invalid_embedding")])
        self.assertEqual(self.database.finish_calls, [])

    async def test_ai_error_details_are_not_returned_and_failure_is_retriable(self):
        self.database.leases = (IndexLease(OWNER, "new", "a" * 32, 1, source_generation=0),)
        self.database.preparations = {"new": IndexPreparation(document("new", "shareable text"), False)}
        self.ai.error = RuntimeError("private upstream detail")

        result = await index_runtime.process_index_queue(self.env, owner_id=OWNER, database=self.database,
            input_converter=lambda value: value, output_converter=lambda value: value)

        self.assertEqual(result.status, "partial")
        self.assertEqual(self.database.fail_calls, [("new", "ai_unavailable")])
        self.assertNotIn("private upstream detail", repr(result))
        self.assertEqual(self.database.finish_calls, [])

    async def test_backfill_only_enqueues_a_bounded_keyset_page(self):
        page = await index_runtime.queue_index_backfill_page(
            self.env, owner_id=OWNER, after_node_id="idea-0", limit=5, database=self.database,
        )
        self.assertEqual(page, self.database.backfill)
        self.assertEqual(self.database.transactions, [True])
        self.assertEqual(self.ai.calls, [])

    async def test_invalid_batch_does_not_open_database(self):
        with self.assertRaises(GraphIndexInvalidRequest):
            await index_runtime.process_index_queue(self.env, owner_id=OWNER, limit=True, database=self.database)
        self.assertEqual(self.database.transactions, [])

    async def test_targeted_claim_only_processes_the_fixed_node_after_closing_database_for_ai(self):
        target = IndexLease(OWNER, "idea-target", "e" * 32, 1, source_generation=0)
        unrelated = IndexLease(OWNER, "idea-unrelated", "f" * 32, 1, source_generation=0)
        self.database.leases = (unrelated, target)
        self.database.preparations = {
            "idea-target": IndexPreparation(document("idea-target", "shareable target"), False),
        }

        result = await index_runtime.process_index_queue(
            self.env, owner_id=OWNER, node_id="idea-target", limit=1, database=self.database,
            input_converter=lambda value: value, output_converter=lambda value: value,
        )

        self.assertEqual(self.database.claimed_node_ids, ["idea-target"])
        self.assertEqual((result.claimed, result.indexed), (1, 1))
        self.assertEqual([item[0] for item in self.ai.calls], [index_runtime.MODEL_IDS["query_embedding"]])
        self.assertEqual([item[0].node_id for item in self.database.finish_calls], ["idea-target"])
        self.assertEqual(self.database.active, 0)

    async def test_completed_target_without_a_queue_row_is_a_noop(self):
        result = await index_runtime.process_index_queue(
            self.env, owner_id=OWNER, node_id="idea-already-indexed", limit=1, database=self.database,
        )
        self.assertEqual((result.claimed, result.indexed, result.failed), (0, 0, 0))
        self.assertEqual(self.ai.calls, [])
        self.assertEqual(self.database.claimed_node_ids, ["idea-already-indexed"])

    async def test_invalid_targeted_claim_does_not_open_database_or_call_ai(self):
        for node_id, limit in ((" idea-target", 1), ("idea-target", 2), ("x" * 201, 1)):
            with self.subTest(node_id=node_id, limit=limit), self.assertRaises(GraphIndexInvalidRequest):
                await index_runtime.process_index_queue(
                    self.env, owner_id=OWNER, node_id=node_id, limit=limit, database=self.database,
                )
        self.assertEqual(self.database.transactions, [])
        self.assertEqual(self.ai.calls, [])

    async def test_database_failure_is_safely_diagnosed_before_becoming_generic(self):
        error = RuntimeError({"C": "42501", "M": "private database text and node-id"})

        class BrokenDatabase(FakeDatabase):
            def cursor_transaction(self, _env, *, write=False):
                @asynccontextmanager
                async def transaction():
                    raise error
                    yield FakeCursor(self)
                return transaction()

        database = BrokenDatabase()
        with patch.object(index_runtime, "record_mcp_failure") as diagnostic:
            with self.assertRaises(GraphIndexUnavailable) as caught:
                await index_runtime.process_index_queue(
                    self.env, owner_id=OWNER, node_id="idea-target", database=database,
                )

        self.assertEqual(diagnostic.call_args.args, (error, "search_index"))
        self.assertNotIn("private database text", str(caught.exception))
        self.assertEqual(self.ai.calls, [])


if __name__ == "__main__":
    unittest.main()
