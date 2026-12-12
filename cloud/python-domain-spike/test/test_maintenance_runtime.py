from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import maintenance_runtime
from index_runtime import IndexRunResult
from maintenance_runtime import INFERENCE_SCOPE, run_maintenance
from nebula.founder_graph_job_store import JobState


NOW = datetime(2026, 12, 12, 3, 0, tzinfo=timezone.utc)


def job(
    identifier,
    *,
    state=JobState.PENDING,
    owner="owner-mvp",
    persisted=True,
    available_at=NOW - timedelta(minutes=1),
):
    return SimpleNamespace(
        id=identifier,
        owner_id=owner,
        state=state,
        candidate_payload_persisted=persisted,
        available_at=available_at,
    )


class FakeDatabase:
    OWNER_ID = "owner-mvp"

    def __init__(self, *, fail_read=False, fail_write_for=()):
        self.fail_read = fail_read
        self.fail_write_for = set(fail_write_for)
        self.events = []
        self.active_write = None
        self.owner_locked = False
        self.current_job = None
        self.current_jobs = {}

    @asynccontextmanager
    async def cursor_transaction(self, _env, *, write=False):
        self.events.append(("begin", write))
        self.active_write = write
        if write:
            self.owner_locked = False
        try:
            if not write and self.fail_read:
                raise RuntimeError("private read details")
            yield SimpleNamespace(write=write)
            if write and self.current_job in self.fail_write_for:
                raise RuntimeError("private report and database details")
            self.events.append(("commit", write))
        except BaseException:
            self.events.append(("rollback", write))
            raise
        finally:
            self.active_write = None
            if write:
                self.owner_locked = False


class MaintenanceRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def store_factory(self, db, jobs, seen):
        test_case = self

        class Store:
            def __init__(self, cursor, *, owner_id):
                self.cursor = cursor
                self.assert_cursor = cursor.write is False
                self.assert_owner = owner_id == "owner-mvp"

            def list_ready_candidate_jobs(self, *, limit, now):
                test_case.assertTrue(self.assert_cursor)
                test_case.assertTrue(self.assert_owner)
                test_case.assertIs(db.active_write, False)
                seen["limit"] = limit
                seen["now"] = now
                return tuple(jobs)

            def get(self, identifier):
                test_case.assertTrue(self.cursor.write)
                test_case.assertTrue(db.owner_locked)
                db.events.append(("reread", identifier))
                if identifier in db.current_jobs:
                    return db.current_jobs[identifier]
                return next((item for item in jobs if item.id == identifier), None)

        return Store

    @staticmethod
    def owner_lock(db):
        def acquire(cursor, owner_id):
            if not cursor.write or db.active_write is not True or owner_id != "owner-mvp":
                raise AssertionError("owner lock must be acquired inside the owner write transaction")
            db.events.append(("owner-lock", owner_id))
            db.owner_locked = True

        return acquire

    async def test_disabled_scope_skips_index_and_only_processes_due_persisted_pending_jobs(self):
        db = FakeDatabase()
        jobs = [
            job("ready"),
            job("future", available_at=NOW + timedelta(minutes=1)),
            job("no-payload", persisted=False),
            job("expired-lease", state=JobState.LEASED),
            job("terminal-failure", state=JobState.FAILED),
            job("foreign", owner="other-owner"),
        ]
        seen = {}
        processed = []
        index_calls = []
        test_case = self

        class Processor:
            def __init__(self, cursor):
                test_case.assertTrue(cursor.write)
                test_case.assertIs(db.active_write, True)

            def process_specific(self, identifier, *, raw_manifest):
                test_case.assertIsNone(raw_manifest)
                test_case.assertIs(db.active_write, True)
                processed.append(identifier)
                return SimpleNamespace(state=JobState.SUCCEEDED)

        async def index_runner(*args, **kwargs):
            index_calls.append((args, kwargs))
            return IndexRunResult("ok", 0, 0, 0, 0, 0, 0)

        result = await run_maintenance(
            SimpleNamespace(SEARCH_INFERENCE_SCOPE="shareable-only-v1 "),
            graph_limit=25,
            database=db,
            index_runner=index_runner,
            job_store_factory=self.store_factory(db, jobs, seen),
            processor_factory=Processor,
            owner_lock=self.owner_lock(db),
            now=NOW,
        )

        self.assertEqual(index_calls, [])
        self.assertEqual(seen["limit"], 20)
        self.assertEqual(seen["now"], NOW)
        self.assertEqual(processed, ["ready"])
        self.assertEqual(result["index"]["status"], "skipped")
        self.assertEqual(result["index"]["succeeded"], 0)
        self.assertEqual(result["index"]["held"], 0)
        self.assertEqual(result["graph"], {
            "status": "ok", "inspected": 6, "eligible": 1,
            "succeeded": 1, "held": 5, "failed": 0,
        })
        self.assertEqual(db.events, [
            ("begin", False), ("commit", False),
            ("begin", True), ("owner-lock", "owner-mvp"),
            ("reread", "ready"), ("commit", True),
        ])

    async def test_exact_scope_runs_bounded_index_and_graph_independently(self):
        db = FakeDatabase()
        seen = {}
        jobs = [job("one")]
        index_calls = []
        test_case = self

        async def index_runner(_env, *, owner_id, limit, database):
            index_calls.append((owner_id, limit, database is db))
            return IndexRunResult("partial", 2, 1, 0, 0, 0, 1)

        class Processor:
            def __init__(self, cursor):
                test_case.assertTrue(cursor.write)

            def process_specific(self, identifier, *, raw_manifest):
                test_case.assertEqual(identifier, "one")
                test_case.assertIsNone(raw_manifest)
                return SimpleNamespace(state="succeeded")

        result = await run_maintenance(
            SimpleNamespace(SEARCH_INFERENCE_SCOPE=INFERENCE_SCOPE),
            index_limit=35,
            graph_limit=21,
            database=db,
            index_runner=index_runner,
            job_store_factory=self.store_factory(db, jobs, seen),
            processor_factory=Processor,
            owner_lock=self.owner_lock(db),
            now=NOW,
        )

        self.assertEqual(index_calls, [("owner-mvp", 20, True)])
        self.assertEqual(seen["limit"], 20)
        self.assertEqual(result["index"], {
            "claimed": 2, "indexed": 1, "unchanged": 0, "removed": 0,
            "requeued": 0, "failed": 1, "succeeded": 1, "held": 0,
            "status": "partial",
        })
        self.assertEqual(result["graph"]["succeeded"], 1)
        self.assertEqual(result["status"], "partial")

    async def test_per_job_database_failure_is_sanitized_and_does_not_stop_later_jobs(self):
        db = FakeDatabase(fail_write_for={"first"})
        jobs = [job("first"), job("second")]
        seen = {}
        processed = []
        test_case = self

        class Processor:
            def __init__(self, cursor):
                test_case.assertTrue(cursor.write)

            def process_specific(self, identifier, *, raw_manifest):
                processed.append(identifier)
                db.current_job = identifier
                return SimpleNamespace(state="succeeded")

        result = await run_maintenance(
            SimpleNamespace(),
            database=db,
            index_runner=lambda *_args, **_kwargs: None,
            job_store_factory=self.store_factory(db, jobs, seen),
            processor_factory=Processor,
            owner_lock=self.owner_lock(db),
            now=NOW,
        )

        self.assertEqual(processed, ["first", "second"])
        self.assertEqual(result["graph"], {
            "status": "partial", "inspected": 2, "eligible": 2,
            "succeeded": 1, "held": 0, "failed": 1,
        })
        self.assertNotIn("private", repr(result))
        self.assertEqual(db.events, [
            ("begin", False), ("commit", False),
            ("begin", True), ("owner-lock", "owner-mvp"),
            ("reread", "first"), ("rollback", True),
            ("begin", True), ("owner-lock", "owner-mvp"),
            ("reread", "second"), ("commit", True),
        ])

    async def test_read_candidate_that_became_leased_or_failed_is_skipped_after_lock(self):
        for changed_state in (JobState.LEASED, JobState.FAILED):
            with self.subTest(state=changed_state):
                db = FakeDatabase()
                read_job = job("ready")
                db.current_jobs["ready"] = job("ready", state=changed_state)
                seen = {}
                processor_calls = []

                class Processor:
                    def __init__(self, cursor):
                        self.assert_write = cursor.write

                    def process_specific(self, identifier, *, raw_manifest):
                        processor_calls.append((identifier, raw_manifest))
                        return SimpleNamespace(state=JobState.SUCCEEDED)

                result = await run_maintenance(
                    SimpleNamespace(),
                    database=db,
                    index_runner=lambda *_args, **_kwargs: None,
                    job_store_factory=self.store_factory(db, [read_job], seen),
                    processor_factory=Processor,
                    owner_lock=self.owner_lock(db),
                    now=NOW,
                )

                self.assertEqual(processor_calls, [])
                self.assertEqual(result["graph"], {
                    "status": "ok", "inspected": 1, "eligible": 1,
                    "succeeded": 0, "held": 1, "failed": 0,
                })
                self.assertLess(
                    db.events.index(("owner-lock", "owner-mvp")),
                    db.events.index(("reread", "ready")),
                )

    async def test_read_database_failure_is_safe_and_index_still_completes(self):
        db = FakeDatabase(fail_read=True)
        index_calls = []

        async def index_runner(*_args, **_kwargs):
            index_calls.append(True)
            return IndexRunResult("ok", 1, 1, 0, 0, 0, 0)

        result = await run_maintenance(
            SimpleNamespace(SEARCH_INFERENCE_SCOPE=INFERENCE_SCOPE),
            database=db,
            index_runner=index_runner,
            job_store_factory=self.store_factory(db, [], {}),
            owner_lock=self.owner_lock(db),
            now=NOW,
        )

        self.assertEqual(index_calls, [True])
        self.assertEqual(result["index"]["indexed"], 1)
        self.assertEqual(result["graph"], {
            "status": "unavailable", "inspected": 0, "eligible": 0,
            "succeeded": 0, "held": 0, "failed": 1,
        })
        self.assertNotIn("private", repr(result))

    async def test_index_exception_is_safe_and_does_not_stop_graph(self):
        db = FakeDatabase()
        seen = {}

        async def index_runner(*_args, **_kwargs):
            raise RuntimeError("private node text and database detail")

        result = await run_maintenance(
            SimpleNamespace(SEARCH_INFERENCE_SCOPE=INFERENCE_SCOPE),
            database=db,
            index_runner=index_runner,
            job_store_factory=self.store_factory(db, [job("ready")], seen),
            processor_factory=lambda _cursor: SimpleNamespace(
                process_specific=lambda *_args, **_kwargs: SimpleNamespace(state="succeeded"),
            ),
            owner_lock=self.owner_lock(db),
            now=NOW,
        )

        self.assertEqual(result["index"], {
            "status": "unavailable", "claimed": 0, "succeeded": 0,
            "held": 0, "failed": 1, "indexed": 0, "unchanged": 0,
            "removed": 0, "requeued": 0,
        })
        self.assertEqual(result["graph"]["succeeded"], 1)
        self.assertNotIn("private", repr(result))

    async def test_invalid_index_limit_does_not_call_index_but_graph_runs(self):
        db = FakeDatabase()
        seen = {}
        index_calls = []

        async def index_runner(*_args, **_kwargs):
            index_calls.append(True)
            return IndexRunResult("ok", 0, 0, 0, 0, 0, 0)

        result = await run_maintenance(
            SimpleNamespace(SEARCH_INFERENCE_SCOPE=INFERENCE_SCOPE),
            index_limit=True,
            database=db,
            index_runner=index_runner,
            job_store_factory=self.store_factory(db, [], seen),
            owner_lock=self.owner_lock(db),
            now=NOW,
        )

        self.assertEqual(index_calls, [])
        self.assertEqual(result["index"]["status"], "unavailable")
        self.assertEqual(result["graph"]["status"], "ok")


class ScheduledDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_hourly_index_does_not_run_graph_jobs_and_respects_scope(self):
        with patch.object(maintenance_runtime, "process_index_queue", new_callable=AsyncMock, return_value="indexed") as index, patch.object(
            maintenance_runtime, "run_maintenance", new_callable=AsyncMock,
        ) as graph:
            disabled = await maintenance_runtime.run_scheduled_maintenance(SimpleNamespace(), "*/15 * * * *")
            self.assertEqual(disabled, {"status": "disabled"})
            index.assert_not_awaited()
            enabled = await maintenance_runtime.run_scheduled_maintenance(
                SimpleNamespace(SEARCH_INFERENCE_SCOPE=INFERENCE_SCOPE), "*/15 * * * *",
            )
            self.assertEqual(enabled, "indexed")
            self.assertEqual(index.call_args.kwargs["limit"], 1)
            graph.assert_not_awaited()

    async def test_daily_dispatch_runs_bounded_maintenance_only_once(self):
        with patch.object(maintenance_runtime, "run_maintenance", new_callable=AsyncMock, return_value="daily") as daily:
            self.assertEqual(await maintenance_runtime.run_scheduled_maintenance(object(), "0 1 * * *"), "daily")
            daily.assert_awaited_once()
            self.assertEqual(await maintenance_runtime.run_scheduled_maintenance(object(), "unknown"), {"status": "ignored"})
            daily.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
