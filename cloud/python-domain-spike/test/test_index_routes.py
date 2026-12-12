from dataclasses import dataclass
from unittest.mock import AsyncMock, patch
import unittest

import index_routes
from test_mcp_routes import FakeRequest
from nebula.founder_graph_postgres_index import IndexBackfillPage


class IndexRouteTests(unittest.IsolatedAsyncioTestCase):
    def request(self, path, body=None, *, owner="owner-mvp", method="POST"):
        return FakeRequest(method, path, body,
            {"content-type": "application/json", "x-local-owner-id": owner})

    async def test_owner_method_and_input_are_checked_before_processing(self):
        with patch.object(index_routes, "process_index_queue", new_callable=AsyncMock) as run:
            cases = [
                (self.request("/search-index/run", {}, owner="foreign-owner"), 403),
                (self.request("/search-index/run", {}, method="GET"), 405),
                (self.request("/search-index/run", {"limit": 21}), 400),
                (self.request("/search-index/run", {"owner_id": "owner-mvp"}), 400),
            ]
            for request, expected in cases:
                result = await index_routes.route_index_request(request, object())
                self.assertEqual(result.status, expected)
            run.assert_not_awaited()

    async def test_backfill_returns_cursor_and_count_without_dumping_node_ids(self):
        page = IndexBackfillPage(("safe-a", "safe-b"), "safe-b")
        with patch.object(index_routes, "queue_index_backfill_page", new_callable=AsyncMock, return_value=page) as backfill:
            result = await index_routes.route_index_request(self.request("/search-index/backfill", {"limit": 2}), object())
        self.assertEqual(result.body, {"queued": 2, "next_cursor": "safe-b"})
        self.assertEqual(backfill.call_args.kwargs["owner_id"], "owner-mvp")

    async def test_processing_returns_only_counts_and_sanitizes_failure(self):
        @dataclass
        class Result:
            status: str = "ok"
            claimed: int = 1
            indexed: int = 1

        with patch.object(index_routes, "process_index_queue", new_callable=AsyncMock, return_value=Result()) as run:
            result = await index_routes.route_index_request(self.request("/search-index/run", {"limit": 1}), object())
            self.assertEqual(result.body, {"status": "ok", "claimed": 1, "indexed": 1})
            run.side_effect = RuntimeError("private source and provider details")
            failed = await index_routes.route_index_request(self.request("/search-index/run", {}), object())
            self.assertEqual((failed.status, failed.body), (503, {"code": "unavailable"}))
