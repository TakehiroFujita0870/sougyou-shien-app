from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json

import pytest

from nebula.founder_graph import Asset, EgressPolicy, Idea, Status
from nebula.founder_graph_candidate_job_processor import (
    CandidateManifestConflictError,
    CandidatePreparationUnavailableError,
    RelationCandidateJobProcessor,
)
from nebula.founder_graph_job_store import (
    CandidatePayloadManifest,
    FounderGraphJobStore,
    GraphJob,
    JobConflictError,
    JobLeaseError,
    JobState,
    JobStoreError,
    _encode_candidate_payload,
)
from nebula.founder_graph_write import InMemoryGraphWriteService
from nebula.idea_brief import IdeaBriefVersion
from nebula.relation_candidate_manifest import CandidateManifestValidationError


OWNER = "owner-candidate-prepare-test"
IDEA = "idea-candidate-prepare-test"
ASSET = "asset-candidate-prepare-test"
BRIEF = "brief-candidate-prepare-test"
MARKDOWN = "## エグゼクティブサマリー\n\nこの案は小さな倉庫を活用できる。\n"
QUOTE = "この案は小さな倉庫を活用できる。"
NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)


class MemoryStageJobStore:
    def __init__(self, brief: IdeaBriefVersion, *, state: JobState = JobState.PENDING):
        self.owner_id = brief.owner_id
        identity = FounderGraphJobStore.job_id_for(brief.owner_id, brief.id)
        leased = state is JobState.LEASED
        self.job = GraphJob(
            id=identity,
            owner_id=brief.owner_id,
            brief_id=brief.id,
            idea_lineage_root_id=brief.idea_lineage_root_id,
            based_on_idea_id=brief.based_on_idea_id,
            state=state,
            attempt_count=1 if leased else 0,
            max_attempts=3,
            available_at=NOW,
            lease_owner="prepared-worker" if leased else None,
            lease_token="lease-existing" if leased else None,
            lease_expires_at=NOW + timedelta(minutes=1) if leased else None,
            last_transition=None,
            last_lease_token=None,
            candidate_ids=None,
            candidate_payload_persisted=False,
            last_error_code=None,
            created_at=NOW,
            updated_at=NOW,
        )
        self.payload: CandidatePayloadManifest | None = None
        self.stage_calls = 0
        self.claim_calls = 0

    def get(self, job_id: str) -> GraphJob | None:
        return self.job if self.job.id == job_id else None

    def stage_candidate_manifest(self, job_id: str, validated: object, *, now=None) -> GraphJob:
        self.stage_calls += 1
        if self.job.id != job_id:
            raise JobStoreError("job is missing")
        if self.job.state is not JobState.PENDING:
            raise JobLeaseError("job is not pending")
        payload, _encoded = _encode_candidate_payload(validated)
        if payload.brief_id != self.job.brief_id or payload.idea_id != self.job.based_on_idea_id:
            raise JobConflictError("candidate binding differs")
        if self.payload is not None:
            if self.payload == payload:
                return self.job
            raise JobConflictError("candidate manifest is immutable")
        self.payload = payload
        self.job = replace(
            self.job,
            candidate_ids=payload.candidate_ids,
            candidate_payload_persisted=True,
            updated_at=now or NOW,
        )
        return self.job

    def claim_specific(self, job_id: str, *, worker_id: str, lease_seconds=60, now=None):
        self.claim_calls += 1
        instant = now or NOW
        if self.job.id != job_id or self.job.state is not JobState.PENDING:
            return None
        self.job = replace(
            self.job,
            state=JobState.LEASED,
            attempt_count=self.job.attempt_count + 1,
            lease_owner=worker_id,
            lease_token=f"lease-{self.job.attempt_count + 1}",
            lease_expires_at=instant + timedelta(seconds=lease_seconds),
        )
        return self.job

    def get_candidate_payloads(self, job_id, lease_token, *, now=None):
        if self.job.id != job_id or self.job.state is not JobState.LEASED or self.job.lease_token != lease_token:
            raise JobLeaseError("lease is inactive")
        return self.payload

    def complete(self, job_id, lease_token, *, now=None):
        if self.job.id != job_id or self.job.lease_token != lease_token:
            raise JobLeaseError("lease is inactive")
        self.job = replace(
            self.job,
            state=JobState.SUCCEEDED,
            lease_owner=None,
            lease_token=None,
            lease_expires_at=None,
            last_error_code=None,
        )
        return self.job

    def fail(self, job_id, lease_token, *, error_code, retry_after_seconds=0, now=None):
        if self.job.id != job_id or self.job.lease_token != lease_token:
            raise JobLeaseError("lease is inactive")
        terminal = self.job.attempt_count >= self.job.max_attempts
        self.job = replace(
            self.job,
            state=JobState.FAILED if terminal else JobState.PENDING,
            lease_owner=None,
            lease_token=None,
            lease_expires_at=None,
            last_error_code=error_code,
        )
        return self.job


def context(*, job_state: JobState = JobState.PENDING):
    writes = InMemoryGraphWriteService(OWNER)
    writes.put_node(
        Idea(id=IDEA, owner_id=OWNER, title="倉庫案", egress_policy=EgressPolicy.LOCAL_ONLY),
        idempotency_key="prepare-idea",
        expected_revision=0,
    )
    writes.put_node(
        Asset(id=ASSET, owner_id=OWNER, name="倉庫", egress_policy=EgressPolicy.LOCAL_ONLY),
        idempotency_key="prepare-asset",
        expected_revision=0,
    )
    brief = IdeaBriefVersion(
        owner_id=OWNER,
        idea_lineage_root_id=IDEA,
        based_on_idea_id=IDEA,
        id=BRIEF,
        revision=1,
        report_markdown=MARKDOWN,
        egress_policy=EgressPolicy.LOCAL_ONLY,
    )
    writes.save_idea_brief(brief, expected_latest_revision=None, idempotency_key="prepare-brief")
    jobs = MemoryStageJobStore(brief, state=job_state)
    processor = RelationCandidateJobProcessor(
        jobs=jobs, writes=writes, brief_store=writes, worker_id="prepare-worker",
    )
    return writes, brief, jobs, processor


def manifest():
    return {
        "version": 1,
        "idea_id": IDEA,
        "candidates": [{
            "source_id": IDEA,
            "target_id": ASSET,
            "predicate": "REUSES",
            "basis": "brief_hypothesis",
            "support": {"quote": QUOTE},
            "evidence_ids": [],
        }],
    }


def test_prepare_persists_quote_free_payload_without_claim_then_processes_from_it():
    writes, brief, jobs, processor = context()
    job_id = jobs.job.id

    prepared = processor.prepare_specific(job_id, raw_manifest=manifest())

    assert prepared is not None
    assert prepared.state is JobState.PENDING
    assert prepared.attempt_count == 0
    assert prepared.candidate_payload_persisted
    assert jobs.claim_calls == 0 and jobs.stage_calls == 1
    assert jobs.payload is not None
    assert jobs.payload.brief_markdown_sha256 == hashlib.sha256(MARKDOWN.encode("utf-8")).hexdigest()
    assert QUOTE not in json.dumps(asdict(jobs.payload), ensure_ascii=False)

    replay = processor.prepare_specific(job_id, raw_manifest=manifest())
    assert replay == prepared
    assert jobs.stage_calls == 2 and jobs.claim_calls == 0

    completed = processor.process_specific(job_id, raw_manifest=None)
    assert completed is not None and completed.state is JobState.SUCCEEDED
    assert completed.attempt_count == 1
    assertions = [node for node in writes.nodes() if node.node_type.value == "relation_assertion"]
    assert len(assertions) == 1 and assertions[0].based_on_brief_id == brief.id


def test_prepared_payload_survives_processing_failure_and_can_be_retried():
    writes, _brief, jobs, processor = context()
    job_id = jobs.job.id
    processor.prepare_specific(job_id, raw_manifest=manifest())
    original_save = writes.save_relation_assertion
    calls = 0

    def fail_once(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("synthetic write interruption")
        return original_save(*args, **kwargs)

    writes.save_relation_assertion = fail_once
    failed = processor.process_specific(job_id, raw_manifest=None)
    assert failed is not None and failed.state is JobState.PENDING
    assert failed.candidate_payload_persisted and failed.last_error_code == "candidate_processing_failed"
    assert failed.attempt_count == 1 and jobs.payload is not None

    writes.save_relation_assertion = original_save
    retried = processor.process_specific(job_id, raw_manifest=None)
    assert retried is not None and retried.state is JobState.SUCCEEDED
    assert retried.attempt_count == 2 and retried.candidate_payload_persisted


def test_prepare_rejects_stale_brief_and_over_64_candidates_without_claiming():
    writes, brief, jobs, processor = context()
    replacement = replace(brief, id="brief-candidate-prepare-v2", revision=2, supersedes_id=brief.id)
    writes.save_idea_brief(
        replacement, expected_latest_revision=1, idempotency_key="prepare-brief-v2",
    )
    with pytest.raises(CandidateManifestConflictError):
        processor.prepare_specific(jobs.job.id, raw_manifest=manifest())
    assert jobs.stage_calls == 0 and jobs.claim_calls == 0 and jobs.job.attempt_count == 0

    writes, _brief, jobs, processor = context()
    too_many = manifest()
    too_many["candidates"] = too_many["candidates"] * 65
    with pytest.raises(CandidateManifestValidationError):
        processor.prepare_specific(jobs.job.id, raw_manifest=too_many)
    assert jobs.stage_calls == 0 and jobs.claim_calls == 0 and jobs.job.attempt_count == 0


@pytest.mark.parametrize("state", [JobState.LEASED, JobState.FAILED, JobState.SUCCEEDED])
def test_prepare_does_not_reopen_leased_or_terminal_jobs(state):
    _writes, _brief, jobs, processor = context(job_state=state)

    with pytest.raises(CandidatePreparationUnavailableError):
        processor.prepare_specific(jobs.job.id, raw_manifest=manifest())

    assert jobs.stage_calls == 0 and jobs.claim_calls == 0


@pytest.mark.parametrize("state", [JobState.LEASED, JobState.FAILED, JobState.SUCCEEDED])
def test_prepared_manifest_replay_reports_real_state_without_reopening_it(state):
    _writes, _brief, jobs, processor = context()
    processor.prepare_specific(jobs.job.id, raw_manifest=manifest())
    jobs.job = replace(jobs.job, state=state)
    stages = jobs.stage_calls
    replay = processor.prepare_specific(jobs.job.id, raw_manifest=manifest())
    assert replay.state is state
    assert jobs.stage_calls == stages and jobs.claim_calls == 0


def test_superseded_prepare_replay_never_reopens_the_old_job():
    _writes, _brief, jobs, processor = context(job_state=JobState.SUPERSEDED)
    assert processor.prepare_specific(jobs.job.id, raw_manifest=manifest()).state is JobState.SUPERSEDED
    assert jobs.stage_calls == jobs.claim_calls == 0


def test_prepare_reports_unavailable_when_existing_store_has_no_staging_capability():
    writes, _brief, jobs, _processor = context()

    class LegacyStore:
        owner_id = OWNER

        def get(self, job_id):
            return jobs.get(job_id)

    processor = RelationCandidateJobProcessor(
        jobs=LegacyStore(), writes=writes, brief_store=writes, worker_id="prepare-worker",
    )
    with pytest.raises(CandidatePreparationUnavailableError) as error:
        processor.prepare_specific(jobs.job.id, raw_manifest=manifest())

    assert error.value.code == "candidate_prepare_unavailable"
    assert jobs.claim_calls == 0
