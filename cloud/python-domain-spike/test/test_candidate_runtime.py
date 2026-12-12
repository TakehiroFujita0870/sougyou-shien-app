from contextlib import asynccontextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import candidate_runtime
from nebula.founder_graph_candidate_job_processor import CandidateManifestConflictError
from nebula.founder_graph_job_store import JobState
from nebula.founder_graph_mcp_research import ResearchWriteReceipt


class CandidateRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def run_job(self, *, state=JobState.SUCCEEDED, error=None, commit_error=False, code=None, omitted=False, prepare_error=None):
        events = []
        receipt = ResearchWriteReceipt("save_idea_brief", "brief-fixed", "idea_brief_version", 1, "fixed-key")
        manifest = None if omitted else {"version": 1, "idea_id": "idea-fixed", "candidates": []}
        cursor = object()

        @asynccontextmanager
        async def transaction(_env, *, write=False):
            self.assertTrue(write)
            events.append("begin")
            try:
                yield cursor
                if commit_error and "process" in events:
                    raise RuntimeError("private database details")
                events.append("commit")
            except BaseException:
                events.append("rollback")
                raise

        class Processor:
            def __init__(inner, **kwargs):
                self.assertEqual(kwargs["worker_id"], "cloud-brief-save")

            def prepare_specific(inner, job_id, *, raw_manifest):
                self.assertEqual(raw_manifest, manifest)
                events.append("prepare")
                if prepare_error:
                    raise prepare_error

            def process_specific(inner, job_id, *, raw_manifest):
                self.assertIsNone(raw_manifest)
                self.assertEqual(job_id, candidate_runtime.FounderGraphJobStore.job_id_for("owner-mvp", "brief-fixed"))
                events.append("process")
                if error:
                    raise error
                return SimpleNamespace(state=state, last_error_code=code) if state is not None else None

        with patch.object(candidate_runtime.database, "cursor_transaction", transaction), patch.object(
            candidate_runtime, "PostgresFounderGraphJobStore", return_value=object(),
        ), patch.object(candidate_runtime, "PostgresRelationWriteService", return_value=object()), patch.object(
            candidate_runtime, "PostgresIdeaBriefWriteService", return_value=SimpleNamespace(owner_id="owner-mvp"),
        ), patch.object(candidate_runtime, "RelationCandidateJobProcessor", Processor):
            result = await candidate_runtime.process_saved_brief(object(), receipt, manifest)
        self.assertEqual(result.target_id, receipt.target_id)
        self.assertEqual(result.idempotency_key, receipt.idempotency_key)
        self.assertNotIn("private", str(result.candidate_processing))
        return result.candidate_processing, events

    async def test_success_is_reported_only_after_commit(self):
        result, events = await self.run_job()
        self.assertEqual(result, {"state": "succeeded", "error_code": None})
        self.assertEqual(events, ["begin", "prepare", "commit", "begin", "process", "commit"])

    async def test_commit_failure_keeps_saved_report_without_guessing_job_state(self):
        result, events = await self.run_job(commit_error=True)
        self.assertEqual(result, {"state": "unavailable", "error_code": "processing_unavailable"})
        self.assertEqual(events[:3], ["begin", "prepare", "commit"])
        self.assertEqual(events[-1], "rollback")

    async def test_processor_failure_does_not_escape_to_saved_report(self):
        result, events = await self.run_job(error=RuntimeError("private report and database details"))
        self.assertEqual(result["state"], "unavailable")
        self.assertEqual(events[-1], "rollback")

    async def test_manifest_conflict_is_truthful_without_overwriting_report(self):
        result, events = await self.run_job(error=CandidateManifestConflictError())
        self.assertEqual(result, {"state": "unavailable", "error_code": "candidate_manifest_conflict"})
        self.assertEqual(events[-1], "rollback")

    async def test_terminal_and_retryable_states_are_not_fabricated_as_success(self):
        for state in (JobState.PENDING, JobState.LEASED, JobState.FAILED, JobState.SUPERSEDED):
            with self.subTest(state=state):
                result, _ = await self.run_job(state=state, code="candidate_processing_failed")
                self.assertEqual(result["state"], state.value)
                self.assertEqual(result["error_code"], "candidate_processing_failed")

    async def test_missing_job_is_unavailable_and_unsafe_error_text_is_removed(self):
        result, _ = await self.run_job(state=None)
        self.assertEqual(result, {"state": "unavailable", "error_code": "job_unavailable"})
        result, _ = await self.run_job(state=JobState.FAILED, code="private body\n")
        self.assertEqual(result, {"state": "failed", "error_code": None})

    async def test_manifest_omitted_replay_reads_the_actual_terminal_state(self):
        result, _ = await self.run_job(state=JobState.SUCCEEDED, omitted=True)
        self.assertEqual(result, {"state": "succeeded", "error_code": None})

    async def test_prepare_failure_never_starts_application_or_loses_saved_receipt(self):
        result, events = await self.run_job(prepare_error=RuntimeError("private candidate"))
        self.assertEqual(result, {"state": "unavailable", "error_code": "processing_unavailable"})
        self.assertEqual(events, ["begin", "prepare", "rollback"])
