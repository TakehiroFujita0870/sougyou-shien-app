from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from nebula.founder_graph_job_store import (
    FounderGraphJobStore,
    JobConflictError,
    JobLeaseError,
    JobState,
    JobStoreError,
    _encode_candidate_payload,
)
from nebula.founder_graph_postgres_job_store import PostgresFounderGraphJobStore
from nebula.founder_graph_postgres_write_common import runtime_node_record


OWNER = "owner-mvp"
NOW = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)


class MemoryCursor:
    """Small DB-API cursor that models read_nodes and append-only snapshots."""

    def __init__(self, records=(), *, isolation="read committed"):
        self.records = {record["element_id"]: deepcopy(record) for record in records}
        self.snapshots = []
        self.isolation = isolation
        self.rows = []
        self.calls = []
        self.connection = self
        self.commit_count = 0
        self.last_fetch_count = 0

    def execute(self, sql, params=()):
        normalized = " ".join(sql.lower().split())
        params = tuple(params)
        self.calls.append((normalized, params))
        self.rows = []
        if "pg_advisory_xact_lock" in normalized:
            self.rows = [(None,)]
        elif normalized == "select current_setting('transaction_isolation')":
            self.rows = [(self.isolation,)]
        elif normalized.startswith("select n.element_id,n.record::text as record") and "candidate_payloads_json" in normalized:
            owner, ready_now, limit = params
            ready_instant = datetime.fromisoformat(ready_now.replace("Z", "+00:00"))
            eligible = []
            for element_id in sorted(self.records):
                base = self.records[element_id]
                if base["properties"].get("owner_id") != owner or "FounderGraphJob" not in base["labels"]:
                    continue
                current = self._latest_record(element_id)
                props = current["properties"]
                if (
                    props.get("state") != "pending"
                    or props.get("candidate_payloads_json") is None
                    or props.get("candidate_manifest_json") is None
                ):
                    continue
                available = datetime.fromisoformat(props["available_at"].replace("Z", "+00:00"))
                if available > ready_instant:
                    continue
                updated = datetime.fromisoformat(props["updated_at"].replace("Z", "+00:00"))
                eligible.append((
                    (available, updated, props["id"]),
                    {"element_id": element_id, "record": json.dumps(current)},
                ))
            eligible.sort(key=lambda item: item[0])
            self.rows = [row for _key, row in eligible[:limit]]
            self.ready_query = normalized
        elif normalized.startswith("select n.element_id,n.record::text as record"):
            owner, pending_now, lease_now, limit = params
            pending_instant = datetime.fromisoformat(pending_now.replace("Z", "+00:00"))
            lease_instant = datetime.fromisoformat(lease_now.replace("Z", "+00:00"))
            eligible = []
            for element_id in sorted(self.records):
                base = self.records[element_id]
                if base["properties"].get("owner_id") != owner or "FounderGraphJob" not in base["labels"]:
                    continue
                current = self._latest_record(element_id)
                props = current["properties"]
                state = props["state"]
                available = datetime.fromisoformat(props["available_at"].replace("Z", "+00:00"))
                expires = props.get("lease_expires_at")
                expires = datetime.fromisoformat(expires.replace("Z", "+00:00")) if expires else None
                if not (
                    state == "failed"
                    or state == "pending" and available <= pending_instant
                    or state == "leased" and expires is not None and expires <= lease_instant
                ):
                    continue
                updated = datetime.fromisoformat(props["updated_at"].replace("Z", "+00:00"))
                eligible.append((
                    (0 if state == "pending" else 1, available, updated, props["id"]),
                    {"element_id": element_id, "record": json.dumps(current)},
                ))
            eligible.sort(key=lambda item: item[0])
            self.rows = [row for _key, row in eligible[:limit]]
            self.inspection_query = normalized
        elif normalized.startswith("select b.element_id,n.record::text as record"):
            owner = params[0]
            wanted_id = params[1] if len(params) > 1 else None
            for element_id in sorted(self.records):
                base = self.records[element_id]
                props = base["properties"]
                if props.get("owner_id") != owner or "FounderGraphJob" not in base["labels"]:
                    continue
                if wanted_id is not None and props.get("id") != wanted_id:
                    continue
                latest = self._latest_record(element_id)
                self.rows.append({"element_id": element_id, "record": json.dumps(latest)})
        elif normalized.startswith("select coalesce(max(snapshot_sequence),0)+1"):
            element_id = params[0]
            maximum = max(
                (row["snapshot_sequence"] for row in self.snapshots if row["element_id"] == element_id),
                default=0,
            )
            self.rows = [(maximum + 1,)]
        elif normalized.startswith("insert into nebula_graph.aggregate_snapshots"):
            element_id, sequence, raw = params
            record = json.loads(raw)
            maximum = max(
                (row["snapshot_sequence"] for row in self.snapshots if row["element_id"] == element_id),
                default=0,
            )
            if sequence != maximum + 1 or record["element_id"] != element_id:
                raise AssertionError("snapshot identity or sequence is invalid")
            self.snapshots.append({
                "element_id": element_id,
                "snapshot_sequence": sequence,
                "record": record,
            })
        else:
            raise AssertionError(f"unexpected SQL: {normalized}")
        return self

    def fetchall(self):
        self.last_fetch_count = len(self.rows)
        return deepcopy(self.rows)

    def commit(self):
        self.commit_count += 1

    def _latest_record(self, element_id):
        rows = [row for row in self.snapshots if row["element_id"] == element_id]
        return deepcopy(max(rows, key=lambda row: row["snapshot_sequence"])["record"]) if rows else deepcopy(self.records[element_id])


def _job_record(*, owner=OWNER, brief_id="brief-1", idea_id="idea-1", max_attempts=5):
    job_id = FounderGraphJobStore.job_id_for(owner, brief_id)
    stored = NOW.isoformat(timespec="microseconds").replace("+00:00", "Z")
    return runtime_node_record(owner, job_id, ("FounderGraphJob",), {
        "id": job_id,
        "owner_id": owner,
        "brief_id": brief_id,
        "idea_lineage_root_id": "idea-root",
        "based_on_idea_id": idea_id,
        "state": "pending",
        "attempt_count": 0,
        "max_attempts": max_attempts,
        "available_at": stored,
        "lease_owner": None,
        "lease_token": None,
        "lease_expires_at": None,
        "last_transition": None,
        "last_lease_token": None,
        "candidate_manifest_json": None,
        "candidate_payloads_json": None,
        "last_error_code": None,
        "created_at": stored,
        "updated_at": stored,
    })


def _manifest(*, candidate_id="candidate-a", brief_id="brief-1", idea_id="idea-1"):
    return SimpleNamespace(
        idea_id=idea_id,
        brief_id=brief_id,
        brief_revision=3,
        brief_markdown_sha256="a" * 64,
        candidates=(SimpleNamespace(
            candidate_id=candidate_id,
            assertion=SimpleNamespace(
                source_id=idea_id,
                source_kind="idea",
                target_id="asset-1",
                target_kind="asset",
                predicate="REUSES",
                basis="brief_hypothesis",
                evidence_ids=(),
            ),
            support=SimpleNamespace(
                kind="quote",
                char_start=10,
                char_end=25,
                section_index=0,
                quote="PRIVATE QUOTE TEXT",
            ),
        ),),
    )


def test_candidate_payload_is_frozen_quote_free_and_completion_is_fenced():
    cursor = MemoryCursor([_job_record()])
    store = PostgresFounderGraphJobStore(cursor, owner_id=OWNER)
    job_id = FounderGraphJobStore.job_id_for(OWNER, "brief-1")

    lease = store.claim_specific(job_id, worker_id="worker-a", now=NOW)
    assert lease is not None and lease.state is JobState.LEASED and lease.attempt_count == 1
    saved = store.persist_candidate_manifest(job_id, lease.lease_token, _manifest(), now=NOW)
    snapshot_count = len(cursor.snapshots)
    replay = store.persist_candidate_manifest(job_id, lease.lease_token, _manifest(), now=NOW + timedelta(seconds=1))
    payload = store.get_candidate_payloads(job_id, lease.lease_token, now=NOW + timedelta(seconds=1))

    assert saved.candidate_ids == ("candidate-a",) and replay == saved
    assert payload is not None and payload.brief_id == "brief-1"
    assert payload.candidates[0].support.char_start == 10
    assert "PRIVATE QUOTE TEXT" not in json.dumps(cursor.snapshots)
    assert len(cursor.snapshots) == snapshot_count
    with pytest.raises(JobConflictError):
        store.persist_candidate_manifest(
            job_id,
            lease.lease_token,
            _manifest(candidate_id="candidate-b"),
            now=NOW + timedelta(seconds=1),
        )

    completed = store.complete(job_id, lease.lease_token, now=NOW + timedelta(seconds=2))
    final_count = len(cursor.snapshots)
    assert completed.state is JobState.SUCCEEDED
    assert store.complete(job_id, lease.lease_token, now=NOW + timedelta(seconds=3)) == completed
    assert len(cursor.snapshots) == final_count
    with pytest.raises(JobLeaseError):
        store.complete(job_id, "stale-token", now=NOW + timedelta(seconds=3))
    with pytest.raises(JobLeaseError):
        store.get_candidate_payloads(job_id, lease.lease_token, now=NOW + timedelta(seconds=3))


def test_expired_lease_is_reclaimed_and_exhaustion_becomes_terminal():
    cursor = MemoryCursor([_job_record(max_attempts=2)])
    store = PostgresFounderGraphJobStore(cursor, owner_id=OWNER)
    job_id = FounderGraphJobStore.job_id_for(OWNER, "brief-1")

    first = store.claim_specific(job_id, worker_id="worker-a", lease_seconds=5, now=NOW)
    second = store.claim_specific(
        job_id,
        worker_id="worker-b",
        lease_seconds=5,
        now=NOW + timedelta(seconds=6),
    )
    assert second is not None and second.attempt_count == 2
    assert second.lease_token != first.lease_token
    with pytest.raises(JobLeaseError):
        store.fail(job_id, first.lease_token, error_code="late", now=NOW + timedelta(seconds=6))

    after_expiry = NOW + timedelta(seconds=12)
    assert store.claim_specific(job_id, worker_id="worker-c", now=after_expiry) is None
    terminal = store.get(job_id)
    assert terminal is not None and terminal.state is JobState.FAILED
    assert terminal.last_error_code == "attempts_exhausted"
    assert terminal.lease_token is None and terminal.lease_expires_at is None
    assert [job.id for job in store.list_inspection_jobs(now=after_expiry)] == [job_id]


def test_explicit_empty_manifest_is_durable_and_distinct_from_missing_payload():
    cursor = MemoryCursor([_job_record()])
    store = PostgresFounderGraphJobStore(cursor, owner_id=OWNER)
    job_id = FounderGraphJobStore.job_id_for(OWNER, "brief-1")
    lease = store.claim_specific(job_id, worker_id="worker-a", now=NOW)
    assert lease is not None
    assert store.get_candidate_payloads(job_id, lease.lease_token, now=NOW) is None

    empty = _manifest()
    empty.candidates = ()
    saved = store.persist_candidate_manifest(job_id, lease.lease_token, empty, now=NOW)
    payload = store.get_candidate_payloads(job_id, lease.lease_token, now=NOW)

    assert saved.candidate_payload_persisted and saved.candidate_ids == ()
    assert payload is not None and payload.candidate_ids == ()


def test_stale_supersession_replay_and_owner_read_scope():
    cursor = MemoryCursor([_job_record(), _job_record(owner="other-owner", brief_id="other-brief")])
    store = PostgresFounderGraphJobStore(cursor, owner_id=OWNER)
    job_id = FounderGraphJobStore.job_id_for(OWNER, "brief-1")
    lease = store.claim_specific(job_id, worker_id="worker-a", now=NOW)
    assert lease is not None

    with pytest.raises(JobLeaseError):
        store.supersede_stale(
            job_id,
            lease.lease_token,
            current_brief_id=lease.brief_id,
            current_idea_id=lease.based_on_idea_id,
            now=NOW,
        )
    superseded = store.supersede_stale(
        job_id,
        lease.lease_token,
        current_brief_id="brief-2",
        current_idea_id=lease.based_on_idea_id,
        now=NOW,
    )
    assert superseded.state is JobState.SUPERSEDED
    assert store.supersede_stale(
        job_id,
        lease.lease_token,
        current_brief_id="brief-2",
        current_idea_id=lease.based_on_idea_id,
        now=NOW + timedelta(seconds=1),
    ) == superseded
    assert store.get(FounderGraphJobStore.job_id_for("other-owner", "other-brief")) is None
    scoped_reads = [
        (sql, params)
        for sql, params in cursor.calls
        if sql.startswith("select b.element_id,n.record::text as record")
    ]
    assert scoped_reads and all(params[0] == OWNER for _, params in scoped_reads)


def test_mutations_require_read_committed_and_acquire_lock_before_query():
    cursor = MemoryCursor([_job_record()], isolation="serializable")
    store = PostgresFounderGraphJobStore(cursor, owner_id=OWNER)

    with pytest.raises(JobStoreError, match="READ COMMITTED"):
        store.claim(worker_id="worker-a", now=NOW)

    assert cursor.snapshots == []
    lock_index = next(index for index, (sql, _) in enumerate(cursor.calls) if "pg_advisory_xact_lock" in sql)
    isolation_index = next(index for index, (sql, _) in enumerate(cursor.calls) if sql.startswith("select current_setting"))
    assert lock_index < isolation_index
    assert cursor.commit_count == 0


def test_inspection_is_owner_scoped_read_only_and_limited_in_query_to_twenty():
    cursor = MemoryCursor([_job_record(brief_id=f"brief-{index}") for index in range(22)])
    store = PostgresFounderGraphJobStore(cursor, owner_id=OWNER)

    jobs = store.list_inspection_jobs(limit=20, now=NOW)

    assert len(jobs) == 20
    assert cursor.snapshots == []
    assert cursor.last_fetch_count == 20
    assert "limit %s" in cursor.inspection_query
    sql, params = next(
        (sql, params)
        for sql, params in reversed(cursor.calls)
        if sql.startswith("select n.element_id,n.record::text as record")
    )
    assert "p->>'state'='pending'" in sql and params[0] == OWNER and params[-1] == 20
    with pytest.raises(JobStoreError):
        store.list_inspection_jobs(limit=21, now=NOW)


def test_inspection_excludes_future_pending_and_live_leases():
    future = _job_record(brief_id="future")
    future["properties"]["available_at"] = (NOW + timedelta(days=1)).isoformat().replace("+00:00", "Z")
    live = _job_record(brief_id="live")
    live["properties"].update({
        "state": "leased",
        "attempt_count": 1,
        "lease_owner": "worker-a",
        "lease_token": "live-token",
        "lease_expires_at": (NOW + timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
    })
    cursor = MemoryCursor([
        _job_record(brief_id="due"),
        future,
        live,
    ])
    store = PostgresFounderGraphJobStore(cursor, owner_id=OWNER)

    jobs = store.list_inspection_jobs(now=NOW)

    assert [job.brief_id for job in jobs] == ["due"]
    assert cursor.last_fetch_count == 1


def test_ready_candidate_query_skips_older_unsubmitted_jobs_and_reads_at_most_twenty():
    unsubmitted = [_job_record(brief_id=f"unsubmitted-{index:02d}") for index in range(25)]
    prepared = []
    for index in range(21):
        brief_id = f"prepared-{index:02d}"
        record = _job_record(brief_id=brief_id)
        record["properties"]["candidate_manifest_json"] = '["candidate-a"]'
        record["properties"]["candidate_payloads_json"] = _encode_candidate_payload(
            _manifest(brief_id=brief_id, idea_id="idea-1"),
        )[1]
        prepared.append(record)
    cursor = MemoryCursor([*unsubmitted, *prepared])
    store = PostgresFounderGraphJobStore(cursor, owner_id=OWNER)

    jobs = store.list_ready_candidate_jobs(limit=20, now=NOW)

    assert len(jobs) == 20
    assert all(job.brief_id.startswith("prepared-") for job in jobs)
    assert all(job.candidate_payload_persisted and job.candidate_ids == ("candidate-a",) for job in jobs)
    assert cursor.snapshots == []
    assert cursor.last_fetch_count == 20
    assert "p->>'candidate_payloads_json' is not null" in cursor.ready_query
    assert "p->>'candidate_manifest_json' is not null" in cursor.ready_query
    assert "limit %s" in cursor.ready_query
    sql, params = next(
        (sql, params)
        for sql, params in reversed(cursor.calls)
        if sql.startswith("select n.element_id,n.record::text as record")
        and "candidate_payloads_json" in sql
    )
    assert "p->>'state'='pending'" in sql and params[0] == OWNER and params[-1] == 20
    with pytest.raises(JobStoreError):
        store.list_ready_candidate_jobs(limit=21, now=NOW)
