from contextlib import asynccontextmanager
import unittest
from unittest.mock import patch

import idea_routes
import index_runtime
from test_asset_routes import FakeRequest
from nebula.founder_graph_write import RevisionConflictError, WriteReceipt


class IdeaRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []
        self.error = None
        self.committed = False
        test = self
        class Port:
            def __init__(self, cursor, owner):
                test.calls.append(("construct", owner))
            def revise_idea(self, **arguments):
                return self._command("revise_idea", **arguments)
            def archive_idea(self, idea_id, **arguments):
                return self._command("archive_idea", idea_id=idea_id, **arguments)
            def restore_idea(self, idea_id, **arguments):
                return self._command("restore_idea", idea_id=idea_id, **arguments)
            def _command(self, operation, **arguments):
                test.calls.append((operation, arguments))
                if test.error:
                    raise test.error
                return WriteReceipt(operation, "idea-next", "idea", arguments["expected_revision"] + 1, arguments["idempotency_key"])
        @asynccontextmanager
        async def transaction(env, *, write):
            self.assertTrue(write)
            yield object()
            self.committed = True
        self.patches = [patch.object(idea_routes, "PostgresIdeaWriteService", Port),
            patch.object(idea_routes.database, "cursor_transaction", transaction)]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    def request(self, path, payload, *, method="POST", owner="owner-mvp"):
        return FakeRequest(method, path, payload, {"content-type": "application/json", "x-local-owner-id": owner})

    async def test_edit_and_lifecycle_accept_initial_revision_zero_and_commit_before_success(self):
        base = {"expected_revision": 0, "idempotency_key": "synthetic-key"}
        response = await idea_routes.route_idea_request(self.request("/ideas/id%2F1",
            {**base, "title": "合成案", "description": ""}, method="PUT"), None)
        self.assertEqual(response.body, {"id": "idea-next", "revision": 1, "replayed": False})
        self.assertTrue(self.committed)
        self.assertEqual(self.calls[-1][1]["idea_id"], "id/1")
        for action in ("archive", "restore"):
            response = await idea_routes.route_idea_request(self.request("/records/idea/id/" + action, base), None)
            self.assertEqual(response.status, 200)
            self.assertEqual(self.calls[-1][0], action + "_idea")

    async def test_only_committed_edits_and_restores_refresh_the_new_idea_revision(self):
        env = object()
        base = {"expected_revision": 0, "idempotency_key": "test-key"}
        for action in ("edit", "archive", "restore"):
            self.committed = False
            commits_seen = []

            async def refresh(*args, **kwargs):
                commits_seen.append(self.committed)
                raise RuntimeError("private detail")

            request = self.request("/ideas/original", {**base, "title": "案", "description": ""}, method="PUT") \
                if action == "edit" else self.request("/records/idea/original/" + action, base)
            with patch.object(index_runtime, "process_index_queue", side_effect=refresh) as indexer:
                response = await idea_routes.route_idea_request(request, env)
            self.assertEqual(response.status, 200)
            if action == "archive":
                indexer.assert_not_awaited()
            else:
                self.assertEqual(commits_seen, [True])
                indexer.assert_awaited_once_with(env, owner_id="owner-mvp", limit=1, node_id="idea-next")

    async def test_owner_and_invalid_input_never_reach_the_writer(self):
        request = self.request("/ideas/id", {}, method="PUT", owner="other")
        self.assertEqual((await idea_routes.route_idea_request(request, None)).status, 403)
        self.assertEqual(request.bytes_read, 0)
        for revision in (True, -1, "0"):
            response = await idea_routes.route_idea_request(self.request("/records/idea/id/archive",
                {"expected_revision": revision, "idempotency_key": "key"}), None)
            self.assertEqual(response.status, 400)
        response = await idea_routes.route_idea_request(self.request("/ideas/id",
            {"title": "合成", "description": "", "expected_revision": 0, "idempotency_key": "key", "egress_policy": "shareable"}, method="PUT"), None)
        self.assertEqual(response.status, 400)
        self.assertEqual(self.calls, [])

    async def test_conflicts_and_unexpected_errors_return_no_private_details(self):
        for error, status in ((RevisionConflictError("private detail"), 409), (RuntimeError("private detail"), 503)):
            self.error = error
            response = await idea_routes.route_idea_request(self.request("/records/idea/id/archive",
                {"expected_revision": 0, "idempotency_key": "key"}), None)
            self.assertEqual(response.status, status)
            self.assertNotIn("private", str(response.body))

    async def test_wrong_methods_and_unrelated_routes_do_not_construct_a_writer(self):
        self.assertIsNone(await idea_routes.route_idea_request(self.request("/home", {}), None))
        self.assertEqual((await idea_routes.route_idea_request(self.request("/ideas/id", {}), None)).status, 405)
        self.assertEqual((await idea_routes.route_idea_request(self.request("/records/idea/id/erase", {}), None)).status, 404)
        self.assertEqual(self.calls, [])
