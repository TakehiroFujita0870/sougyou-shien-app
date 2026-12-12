"""Owner-scoped GraphJob transitions over append-only Postgres snapshots.

The caller supplies a READ COMMITTED transaction and owns its commit or
rollback. Writes take the shared owner advisory transaction lock and append a
new aggregate snapshot; this adapter never opens a connection or commits.
"""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import datetime, timedelta
import json
from secrets import token_urlsafe
from typing import Any

from .founder_graph_job_store import (
    CandidatePayloadManifest,
    FounderGraphJobStore,
    GraphJob,
    JobConflictError,
    JobLeaseError,
    JobState,
    JobStoreError,
    _ERROR_CODE,
    _encode_candidate_payload,
    _identifier,
    _job_from_row,
    _parse_candidate_payload,
    _stored_time,
    _time,
)


_SELECT_ISOLATION = "SELECT current_setting('transaction_isolation')"
_JOB_ROWS = """SELECT b.element_id,n.record::text AS record
FROM nebula_graph.base_nodes b
JOIN nebula_graph.read_nodes n ON n.element_id=b.element_id
WHERE b.record->'properties'->>'owner_id'=%s
  AND (b.record->'labels') ? 'FounderGraphJob'
ORDER BY b.element_id"""
_JOB_BY_ID = """SELECT b.element_id,n.record::text AS record
FROM nebula_graph.base_nodes b
JOIN nebula_graph.read_nodes n ON n.element_id=b.element_id
WHERE b.record->'properties'->>'owner_id'=%s
  AND b.record->'properties'->>'id'=%s
  AND (b.record->'labels') ? 'FounderGraphJob'
ORDER BY b.element_id"""
_INSPECTION_ROWS = """SELECT n.element_id,n.record::text AS record
FROM nebula_graph.read_nodes n
CROSS JOIN LATERAL (SELECT n.record->'properties' AS p) x
WHERE p->>'owner_id'=%s
  AND (n.record->'labels') ? 'FounderGraphJob'
  AND (
       p->>'state'='failed'
    OR (p->>'state'='pending' AND (p->>'available_at')::timestamptz <= %s::timestamptz)
    OR (p->>'state'='leased' AND (p->>'lease_expires_at')::timestamptz <= %s::timestamptz)
  )
ORDER BY CASE WHEN p->>'state'='pending' THEN 0 ELSE 1 END,
         (p->>'available_at')::timestamptz ASC,
         (p->>'updated_at')::timestamptz ASC,
         p->>'id' ASC
LIMIT %s"""
_READY_CANDIDATE_ROWS = """SELECT n.element_id,n.record::text AS record
FROM nebula_graph.read_nodes n
CROSS JOIN LATERAL (SELECT n.record->'properties' AS p) x
WHERE p->>'owner_id'=%s
  AND (n.record->'labels') ? 'FounderGraphJob'
  AND p->>'state'='pending'
  AND (p->>'available_at')::timestamptz <= %s::timestamptz
  AND p->>'candidate_payloads_json' IS NOT NULL
  AND p->>'candidate_manifest_json' IS NOT NULL
ORDER BY (p->>'available_at')::timestamptz ASC,
         (p->>'updated_at')::timestamptz ASC,
         p->>'id' ASC
LIMIT %s"""
_NEXT_SNAPSHOT = """SELECT COALESCE(MAX(snapshot_sequence),0)+1
FROM nebula_graph.aggregate_snapshots WHERE element_id=%s"""
_INSERT_SNAPSHOT = """INSERT INTO nebula_graph.aggregate_snapshots
(element_id,snapshot_sequence,record) VALUES(%s,%s,%s::jsonb)"""


def _column(row: Any, index: int, name: str) -> Any:
    if isinstance(row, Mapping):
        if name in row:
            return row[name]
        return tuple(row.values())[index]
    return row[index]


def _record_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, (bytes, bytearray, memoryview)):
        try:
            value = bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            raise JobStoreError("persisted job record is invalid") from None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, json.JSONDecodeError):
            raise JobStoreError("persisted job record is invalid") from None
    if not isinstance(value, Mapping):
        raise JobStoreError("persisted job record is invalid")
    record = dict(value)
    if (
        record.get("record_type") != "node"
        or not isinstance(record.get("element_id"), str)
        or not isinstance(record.get("labels"), list)
        or "FounderGraphJob" not in record["labels"]
        or not isinstance(record.get("properties"), Mapping)
    ):
        raise JobStoreError("persisted job record is invalid")
    return record


def _decode_record(value: Any, *, owner_id: str) -> tuple[dict[str, Any], GraphJob]:
    record = _record_mapping(value)
    job = _job_from_row({"job": dict(record["properties"])})
    if job is None or job.owner_id != owner_id:
        raise JobStoreError("persisted job owner is invalid")
    return record, job


class PostgresFounderGraphJobStore:
    """Postgres-backed implementation of the canonical GraphJob contract."""

    def __init__(self, cursor: Any, *, owner_id: str) -> None:
        if cursor is None or not callable(getattr(cursor, "execute", None)):
            raise JobStoreError("a Postgres cursor is required")
        self._cursor = cursor
        self.owner_id = _identifier(owner_id, "owner_id")

    @staticmethod
    def job_id_for(owner_id: str, brief_id: str) -> str:
        """Return the canonical durable job ID for an owner and saved Brief."""
        return FounderGraphJobStore.job_id_for(owner_id, brief_id)

    def _ensure_write_transaction(self) -> None:
        """Acquire the shared lock before reads and require READ COMMITTED."""
        try:
            self._cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                ("nebula-write:" + self.owner_id,),
            )
            self._cursor.fetchall()
            self._cursor.execute(_SELECT_ISOLATION)
            rows = self._cursor.fetchall()
        except Exception:
            raise JobStoreError("job transaction lock or isolation could not be checked") from None
        if len(rows) != 1 or str(_column(rows[0], 0, "current_setting")).casefold() != "read committed":
            raise JobStoreError("job writes require READ COMMITTED isolation")

    def _read_jobs(self, job_id: str | None = None) -> list[tuple[str, dict[str, Any], GraphJob]]:
        if job_id is None:
            self._cursor.execute(_JOB_ROWS, (self.owner_id,))
        else:
            self._cursor.execute(_JOB_BY_ID, (self.owner_id, _identifier(job_id, "job_id")))
        rows = self._cursor.fetchall()
        jobs: list[tuple[str, dict[str, Any], GraphJob]] = []
        seen: set[str] = set()
        for row in rows:
            element_id = _column(row, 0, "element_id")
            if not isinstance(element_id, str) or not element_id:
                raise JobStoreError("persisted job element identity is invalid")
            record, job = _decode_record(_column(row, 1, "record"), owner_id=self.owner_id)
            if record["element_id"] != element_id or job.id in seen:
                raise JobStoreError("persisted job identity is ambiguous")
            seen.add(job.id)
            jobs.append((element_id, record, job))
        if job_id is not None and len(jobs) > 1:
            raise JobStoreError("persisted job identity is ambiguous")
        return jobs

    def _append_snapshot(
        self,
        element_id: str,
        record: Mapping[str, Any],
        changes: Mapping[str, Any],
    ) -> tuple[dict[str, Any], GraphJob]:
        updated_record = deepcopy(dict(record))
        properties = dict(updated_record["properties"])
        properties.update(changes)
        updated_record["properties"] = properties
        _validated_record, job = _decode_record(updated_record, owner_id=self.owner_id)
        try:
            self._cursor.execute(_NEXT_SNAPSHOT, (element_id,))
            rows = self._cursor.fetchall()
            if len(rows) != 1:
                raise JobStoreError("job snapshot sequence is unavailable")
            sequence = _column(rows[0], 0, "coalesce")
            if type(sequence) is not int or sequence < 1:
                raise JobStoreError("job snapshot sequence is invalid")
            serialized = json.dumps(
                updated_record,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            self._cursor.execute(_INSERT_SNAPSHOT, (element_id, sequence, serialized))
        except JobStoreError:
            raise
        except Exception:
            raise JobStoreError("job snapshot could not be appended") from None
        return updated_record, job

    def get(self, job_id: str) -> GraphJob | None:
        jobs = self._read_jobs(job_id)
        return jobs[0][2] if jobs else None

    def claim(
        self,
        *,
        worker_id: str,
        lease_seconds: int = 60,
        now: datetime | None = None,
    ) -> GraphJob | None:
        return self._claim(None, worker_id=worker_id, lease_seconds=lease_seconds, now=now)

    def claim_specific(
        self,
        job_id: str,
        *,
        worker_id: str,
        lease_seconds: int = 60,
        now: datetime | None = None,
    ) -> GraphJob | None:
        """Claim only this owner-scoped job, without consuming another job."""
        return self._claim(
            _identifier(job_id, "job_id"),
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            now=now,
        )

    def _claim(
        self,
        job_id: str | None,
        *,
        worker_id: str,
        lease_seconds: int,
        now: datetime | None,
    ) -> GraphJob | None:
        worker = _identifier(worker_id, "worker_id")
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise JobStoreError("lease_seconds must be between 1 and 3600")
        instant = _time(now)
        self._ensure_write_transaction()
        jobs = self._read_jobs(job_id)

        for index, (element_id, record, job) in enumerate(jobs):
            if (
                job.state is JobState.LEASED
                and (job_id is None or job.id == job_id)
                and job.lease_expires_at is not None
                and job.lease_expires_at <= instant
                and job.attempt_count >= job.max_attempts
            ):
                updated_record, updated_job = self._append_snapshot(
                    element_id,
                    record,
                    {
                        "state": JobState.FAILED.value,
                        "last_error_code": "attempts_exhausted",
                        "lease_owner": None,
                        "lease_token": None,
                        "lease_expires_at": None,
                        "updated_at": _stored_time(instant),
                    },
                )
                jobs[index] = (element_id, updated_record, updated_job)

        def active_for_worker(job: GraphJob) -> bool:
            return (
                job.state is JobState.LEASED
                and job.lease_owner == worker
                and job.lease_expires_at is not None
                and job.lease_expires_at > instant
            )

        eligible = [
            item
            for item in jobs
            if active_for_worker(item[2])
            or (
                item[2].available_at <= instant
                and item[2].attempt_count < item[2].max_attempts
                and (
                    item[2].state is JobState.PENDING
                    or (
                        item[2].state is JobState.LEASED
                        and item[2].lease_expires_at is not None
                        and item[2].lease_expires_at <= instant
                    )
                )
            )
        ]
        eligible.sort(
            key=lambda item: (
                0 if active_for_worker(item[2]) else 1,
                item[2].available_at,
                item[2].created_at,
                item[2].id,
            )
        )
        if not eligible:
            return None
        element_id, record, job = eligible[0]
        if active_for_worker(job):
            return job
        token = token_urlsafe(32)
        _updated_record, claimed = self._append_snapshot(
            element_id,
            record,
            {
                "state": JobState.LEASED.value,
                "attempt_count": job.attempt_count + 1,
                "lease_owner": worker,
                "lease_token": token,
                "lease_expires_at": _stored_time(instant + timedelta(seconds=lease_seconds)),
                "updated_at": _stored_time(instant),
            },
        )
        return claimed

    def persist_candidate_manifest(
        self,
        job_id: str,
        lease_token: str,
        validated_manifest: Any,
        *,
        now: datetime | None = None,
    ) -> GraphJob:
        """Freeze candidate IDs and quote-free retry payload under the live lease."""
        payload, payload_json = _encode_candidate_payload(validated_manifest)
        encoded_ids = json.dumps(payload.candidate_ids, ensure_ascii=True, separators=(",", ":"))
        instant = _time(now)
        normalized_id = _identifier(job_id, "job_id")
        self._ensure_write_transaction()
        jobs = self._read_jobs(normalized_id)
        if not jobs:
            raise JobLeaseError("job lease is no longer active")
        element_id, record, job = jobs[0]
        active = (
            job.state is JobState.LEASED
            and job.lease_token == lease_token
            and job.lease_expires_at is not None
            and job.lease_expires_at > instant
        )
        properties = record["properties"]
        existing_ids = properties.get("candidate_manifest_json")
        existing_payload = properties.get("candidate_payloads_json")
        if not active:
            raise JobLeaseError("job lease is no longer active")
        if properties.get("based_on_idea_id") != payload.idea_id or job.brief_id != payload.brief_id:
            raise JobConflictError("candidate manifest is immutable")
        if existing_ids is not None or existing_payload is not None:
            if existing_ids == encoded_ids and existing_payload == payload_json:
                return job
            raise JobConflictError("candidate manifest is immutable")
        _updated_record, saved = self._append_snapshot(
            element_id,
            record,
            {
                "candidate_manifest_json": encoded_ids,
                "candidate_payloads_json": payload_json,
                "updated_at": _stored_time(instant),
            },
        )
        return saved

    def stage_candidate_manifest(
        self,
        job_id: str,
        validated_manifest: Any,
        *,
        now: datetime | None = None,
    ) -> GraphJob:
        """Persist quote-free candidates on a pending job without taking a lease."""
        payload, payload_json = _encode_candidate_payload(validated_manifest)
        encoded_ids = json.dumps(payload.candidate_ids, ensure_ascii=True, separators=(",", ":"))
        instant = _time(now)
        normalized_id = _identifier(job_id, "job_id")
        self._ensure_write_transaction()
        jobs = self._read_jobs(normalized_id)
        if not jobs:
            raise JobStoreError("candidate staging job is unavailable")
        element_id, record, job = jobs[0]
        properties = record["properties"]
        if job.state is not JobState.PENDING:
            raise JobLeaseError("candidate staging requires a pending job")
        if any(properties.get(name) is not None for name in ("lease_owner", "lease_token", "lease_expires_at")):
            raise JobLeaseError("candidate staging cannot replace an active lease")
        if properties.get("based_on_idea_id") != payload.idea_id or job.brief_id != payload.brief_id:
            raise JobConflictError("candidate manifest is immutable")

        existing_ids = properties.get("candidate_manifest_json")
        existing_payload = properties.get("candidate_payloads_json")
        if existing_ids is not None or existing_payload is not None:
            if existing_ids == encoded_ids and existing_payload == payload_json:
                return job
            raise JobConflictError("candidate manifest is immutable")

        _updated_record, staged = self._append_snapshot(
            element_id,
            record,
            {
                "candidate_manifest_json": encoded_ids,
                "candidate_payloads_json": payload_json,
                "updated_at": _stored_time(instant),
            },
        )
        return staged

    def get_candidate_payloads(
        self,
        job_id: str,
        lease_token: str,
        *,
        now: datetime | None = None,
    ) -> CandidatePayloadManifest | None:
        """Read retry payload only while the current lease remains active."""
        instant = _time(now)
        jobs = self._read_jobs(job_id)
        if not jobs:
            raise JobLeaseError("job lease is no longer active")
        _element_id, record, job = jobs[0]
        if not (
            job.state is JobState.LEASED
            and job.lease_token == lease_token
            and job.lease_expires_at is not None
            and job.lease_expires_at > instant
        ):
            raise JobLeaseError("job lease is no longer active")
        raw = record["properties"].get("candidate_payloads_json")
        if raw is None:
            return None
        payload = _parse_candidate_payload(raw)
        if payload.brief_id != job.brief_id or payload.idea_id != job.based_on_idea_id:
            raise JobStoreError("persisted candidate payload is bound to another Brief")
        return payload

    def complete(self, job_id: str, lease_token: str, *, now: datetime | None = None) -> GraphJob:
        instant = _time(now)
        return self._finish(job_id, lease_token, transition="complete", now=instant)

    def fail(
        self,
        job_id: str,
        lease_token: str,
        *,
        error_code: str,
        retry_after_seconds: int = 0,
        now: datetime | None = None,
    ) -> GraphJob:
        code = _identifier(error_code, "error_code").casefold()
        if not _ERROR_CODE.fullmatch(code):
            raise JobStoreError("error_code must be a short machine-readable code")
        if type(retry_after_seconds) is not int or not 0 <= retry_after_seconds <= 86_400:
            raise JobStoreError("retry_after_seconds must be between 0 and 86400")
        instant = _time(now)
        return self._finish(
            job_id,
            lease_token,
            transition="fail",
            now=instant,
            error_code=code,
            retry_after_seconds=retry_after_seconds,
        )

    def _finish(
        self,
        job_id: str,
        lease_token: str,
        *,
        transition: str,
        now: datetime,
        error_code: str | None = None,
        retry_after_seconds: int = 0,
    ) -> GraphJob:
        normalized_id = _identifier(job_id, "job_id")
        self._ensure_write_transaction()
        jobs = self._read_jobs(normalized_id)
        if not jobs:
            raise JobLeaseError("job lease is no longer active")
        element_id, record, job = jobs[0]
        active = (
            job.state is JobState.LEASED
            and job.lease_token == lease_token
            and job.lease_expires_at is not None
            and job.lease_expires_at > now
        )
        if transition == "complete":
            replay = (
                job.state is JobState.SUCCEEDED
                and job.last_transition == "complete"
                and job.last_lease_token == lease_token
            )
            if not active and not replay:
                raise JobLeaseError("job lease is no longer active")
            if replay:
                return job
            changes = {
                "last_transition": "complete",
                "last_lease_token": lease_token,
                "state": JobState.SUCCEEDED.value,
                "lease_owner": None,
                "lease_token": None,
                "lease_expires_at": None,
                "last_error_code": None,
                "updated_at": _stored_time(now),
            }
        elif transition == "fail":
            replay = (
                job.state in {JobState.PENDING, JobState.FAILED}
                and job.last_transition == "fail"
                and job.last_lease_token == lease_token
            )
            if not active and not replay:
                raise JobLeaseError("job lease is no longer active")
            if replay:
                return job
            changes = {
                "state": (
                    JobState.FAILED.value
                    if job.attempt_count >= job.max_attempts
                    else JobState.PENDING.value
                ),
                "last_transition": "fail",
                "last_lease_token": lease_token,
                "available_at": _stored_time(now + timedelta(seconds=retry_after_seconds)),
                "last_error_code": error_code,
                "lease_owner": None,
                "lease_token": None,
                "lease_expires_at": None,
                "updated_at": _stored_time(now),
            }
        else:
            raise JobStoreError("job transition is unsupported")
        _updated_record, updated = self._append_snapshot(element_id, record, changes)
        return updated

    def supersede_stale(
        self,
        job_id: str,
        lease_token: str,
        *,
        current_brief_id: str,
        current_idea_id: str,
        now: datetime | None = None,
    ) -> GraphJob:
        """Supersede a live lease only after its Brief or Idea has changed."""
        instant = _time(now)
        current_brief = _identifier(current_brief_id, "current_brief_id")
        current_idea = _identifier(current_idea_id, "current_idea_id")
        normalized_id = _identifier(job_id, "job_id")
        self._ensure_write_transaction()
        jobs = self._read_jobs(normalized_id)
        if not jobs:
            raise JobLeaseError("job lease is no longer active")
        element_id, record, job = jobs[0]
        active = (
            job.state is JobState.LEASED
            and job.lease_token == lease_token
            and job.lease_expires_at is not None
            and job.lease_expires_at > instant
            and (job.brief_id != current_brief or job.based_on_idea_id != current_idea)
        )
        replay = (
            job.state is JobState.SUPERSEDED
            and job.last_transition == "supersede"
            and job.last_lease_token == lease_token
        )
        if not active and not replay:
            raise JobLeaseError("job lease is no longer active")
        if replay:
            return job
        _updated_record, updated = self._append_snapshot(
            element_id,
            record,
            {
                "state": JobState.SUPERSEDED.value,
                "last_transition": "supersede",
                "last_lease_token": lease_token,
                "last_error_code": "stale_version",
                "lease_owner": None,
                "lease_token": None,
                "lease_expires_at": None,
                "updated_at": _stored_time(instant),
            },
        )
        return updated

    def list_inspection_jobs(
        self,
        *,
        limit: int = 20,
        now: datetime | None = None,
    ) -> tuple[GraphJob, ...]:
        """Read due pending, expired leased, and failed jobs without claiming."""
        if type(limit) is not int or not 1 <= limit <= 20:
            raise JobStoreError("inspection limit must be between 1 and 20")
        instant = _time(now)
        stored_now = _stored_time(instant)
        self._cursor.execute(
            _INSPECTION_ROWS,
            (self.owner_id, stored_now, stored_now, limit),
        )
        rows = self._cursor.fetchall()
        if len(rows) > limit:
            raise JobStoreError("inspection query exceeded its row limit")
        jobs: list[GraphJob] = []
        seen_ids: set[str] = set()
        for row in rows:
            element_id = _column(row, 0, "element_id")
            if not isinstance(element_id, str) or not element_id:
                raise JobStoreError("inspection job element identity is invalid")
            record, job = _decode_record(_column(row, 1, "record"), owner_id=self.owner_id)
            if record.get("element_id") != element_id or job.id in seen_ids:
                raise JobStoreError("inspection job identity is ambiguous")
            seen_ids.add(job.id)
            if not (
                job.state is JobState.FAILED
                or job.state is JobState.PENDING and job.available_at <= instant
                or job.state is JobState.LEASED and job.lease_expires_at is not None
                and job.lease_expires_at <= instant
            ):
                raise JobStoreError("inspection query returned an ineligible job")
            jobs.append(job)
        sort_keys = [
            (
                0 if job.state is JobState.PENDING else 1,
                job.available_at,
                job.updated_at,
                job.id,
            )
            for job in jobs
        ]
        if sort_keys != sorted(sort_keys):
            raise JobStoreError("inspection query returned jobs in the wrong order")
        return tuple(jobs)

    def list_ready_candidate_jobs(
        self,
        *,
        limit: int = 20,
        now: datetime | None = None,
    ) -> tuple[GraphJob, ...]:
        """Read only due pending jobs with a canonical persisted candidate payload."""
        if type(limit) is not int or not 1 <= limit <= 20:
            raise JobStoreError("ready candidate limit must be between 1 and 20")
        instant = _time(now)
        self._cursor.execute(
            _READY_CANDIDATE_ROWS,
            (self.owner_id, _stored_time(instant), limit),
        )
        rows = self._cursor.fetchall()
        if len(rows) > limit:
            raise JobStoreError("ready candidate query exceeded its row limit")
        jobs: list[GraphJob] = []
        seen_ids: set[str] = set()
        for row in rows:
            element_id = _column(row, 0, "element_id")
            if not isinstance(element_id, str) or not element_id:
                raise JobStoreError("ready candidate element identity is invalid")
            record, job = _decode_record(_column(row, 1, "record"), owner_id=self.owner_id)
            properties = record["properties"]
            if (
                record.get("element_id") != element_id
                or job.id in seen_ids
                or properties.get("candidate_manifest_json") is None
                or properties.get("candidate_payloads_json") is None
                or job.state is not JobState.PENDING
                or job.available_at > instant
                or not job.candidate_payload_persisted
                or job.candidate_ids is None
            ):
                raise JobStoreError("ready candidate query returned an ineligible job")
            seen_ids.add(job.id)
            jobs.append(job)
        sort_keys = [(job.available_at, job.updated_at, job.id) for job in jobs]
        if sort_keys != sorted(sort_keys):
            raise JobStoreError("ready candidate query returned jobs in the wrong order")
        return tuple(jobs)


__all__ = ["PostgresFounderGraphJobStore"]
