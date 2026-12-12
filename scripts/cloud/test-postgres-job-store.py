"""Synthetic PostgreSQL 17 integration check for durable GraphJob transitions.

Run with: uv run --locked --with pg8000==1.31.8 python scripts/cloud/test-postgres-job-store.py
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from time import sleep
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

import pg8000.dbapi
from nebula.founder_graph_job_store import (
    FounderGraphJobStore,
    JobConflictError,
    JobLeaseError,
    JobState,
    JobStoreError,
)
from nebula.founder_graph_postgres_job_store import PostgresFounderGraphJobStore
from nebula.founder_graph_postgres_write_common import runtime_node_record


OWNER = "owner-mvp"
CONTAINER = f"nebula-job-store-{os.getpid()}"
DOCKER = os.environ.get("NEBULA_DOCKER_CLI", "docker")
NOW = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
pg8000.dbapi.paramstyle = "pyformat"


def docker(*args, input_text=None, check=True):
    result = subprocess.run(
        [DOCKER, *args], input=input_text, text=True, capture_output=True, timeout=120,
    )
    if check and result.returncode:
        raise RuntimeError("isolated Docker operation failed")
    return result.stdout.strip()


def psql(sql):
    return docker(
        "exec", "-i", CONTAINER, "psql", "-X", "-U", "postgres",
        "-v", "ON_ERROR_STOP=1", "-qAt", input_text=sql,
    )


def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def writer_connection(port: int):
    connection = pg8000.dbapi.connect(
        host="127.0.0.1", port=port, user="postgres", database="postgres", timeout=5,
    )
    cursor = connection.cursor()
    cursor.execute("SET ROLE nebula_graph_writer")
    connection.commit()
    return connection, cursor


def stored_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def job_record(
    brief_id: str,
    *,
    idea_id: str | None = None,
    max_attempts: int = 5,
    state: str = "pending",
    attempt_count: int = 0,
    available_at: datetime = NOW,
    lease_expires_at: datetime | None = None,
):
    identity = FounderGraphJobStore.job_id_for(OWNER, brief_id)
    timestamp = stored_time(NOW)
    return runtime_node_record(OWNER, identity, ("FounderGraphJob",), {
        "id": identity,
        "owner_id": OWNER,
        "brief_id": brief_id,
        "idea_lineage_root_id": f"lineage-{brief_id}",
        "based_on_idea_id": idea_id or f"idea-{brief_id}",
        "state": state,
        "attempt_count": attempt_count,
        "max_attempts": max_attempts,
        "available_at": stored_time(available_at),
        "lease_owner": "synthetic-live-worker" if state == "leased" else None,
        "lease_token": f"synthetic-live-token-{brief_id}" if state == "leased" else None,
        "lease_expires_at": stored_time(lease_expires_at) if lease_expires_at else None,
        "last_transition": None,
        "last_lease_token": None,
        "candidate_manifest_json": None,
        "candidate_payloads_json": None,
        "last_error_code": None,
        "created_at": timestamp,
        "updated_at": timestamp,
    })


def seed_jobs(cursor, *records):
    for record in records:
        cursor.execute(
            "INSERT INTO nebula_graph.runtime_nodes(element_id,record) VALUES(%s,%s::jsonb)",
            (
                record["element_id"],
                json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            ),
        )


def candidate_manifest(
    brief_id: str,
    idea_id: str,
    *,
    candidate_id: str = "synthetic-candidate-1",
):
    candidate = SimpleNamespace(
        candidate_id=candidate_id,
        assertion=SimpleNamespace(
            source_id=idea_id,
            source_kind="idea",
            target_id="synthetic-asset-1",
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
            quote="synthetic private quote text",
        ),
    )
    return SimpleNamespace(
        idea_id=idea_id,
        brief_id=brief_id,
        brief_revision=1,
        brief_markdown_sha256="b" * 64,
        candidates=(candidate,),
    )


def read_job(cursor, job_id: str):
    cursor.execute(
        "SELECT record::text FROM nebula_graph.read_nodes "
        "WHERE record->'properties'->>'owner_id'=%s "
        "AND record->'properties'->>'id'=%s "
        "AND (record->'labels') ? 'FounderGraphJob'",
        (OWNER, job_id),
    )
    rows = cursor.fetchall()
    if len(rows) != 1:
        raise AssertionError("expected one synthetic GraphJob")
    raw = rows[0][0]
    return json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)


def job_snapshot_count(cursor, job_id: str) -> int:
    cursor.execute(
        "SELECT count(*) FROM nebula_graph.aggregate_snapshots s "
        "JOIN nebula_graph.base_nodes b ON b.element_id=s.element_id "
        "WHERE b.record->'properties'->>'owner_id'=%s "
        "AND b.record->'properties'->>'id'=%s",
        (OWNER, job_id),
    )
    return cursor.fetchone()[0]


def connect_store(port: int):
    connection, cursor = writer_connection(port)
    return connection, cursor, PostgresFounderGraphJobStore(cursor, owner_id=OWNER)


class TrackingCursor:
    """Track result size from the real inspection SELECT without changing it."""

    def __init__(self, cursor):
        self._cursor = cursor
        self.last_sql = ""
        self.last_fetch_count = 0

    def execute(self, sql, params=()):
        self.last_sql = " ".join(sql.lower().split())
        self._cursor.execute(sql, params)
        return self

    def fetchall(self):
        rows = self._cursor.fetchall()
        if self.last_sql.startswith("select n.element_id,n.record::text as record"):
            self.last_fetch_count = len(rows)
        return rows


def main():
    started = False
    connections = []
    stage = "container"
    try:
        docker(
            "run", "--rm", "-d", "--name", CONTAINER, "--label",
            "nebula.purpose=postgres-job-store-test",
            "-p", "127.0.0.1::5432", "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
            "postgres:17-alpine",
        )
        started = True
        for _ in range(60):
            if "accepting connections" in docker(
                "exec", CONTAINER, "pg_isready", "-h", "127.0.0.1", "-U", "postgres", check=False,
            ):
                break
            sleep(0.5)
        else:
            raise RuntimeError("isolated PostgreSQL readiness failed")

        stage = "schema and synthetic jobs"
        psql("CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN; CREATE ROLE service_role NOLOGIN;")
        for name in (
            "graph-store.sql",
            "graph-reader.sql",
            "graph-runtime.sql",
            "graph-aggregate.sql",
            "graph-runtime-integrity.sql",
        ):
            psql((ROOT / "scripts" / "cloud" / name).read_text(encoding="utf-8"))
        port = int(docker("port", CONTAINER, "5432/tcp").splitlines()[0].rsplit(":", 1)[1])
        connection, cursor = writer_connection(port)
        connections.append(connection)
        store = PostgresFounderGraphJobStore(cursor, owner_id=OWNER)
        seed_jobs(
            cursor,
            job_record("job-competing"),
            job_record("job-terminal", max_attempts=1),
            job_record("job-expiry", max_attempts=2),
            job_record("job-manifest"),
            job_record("job-stage-race"),
            job_record("job-stage-rollback"),
            job_record("inspection-future", available_at=NOW + timedelta(days=1)),
            job_record(
                "inspection-live",
                state="leased",
                attempt_count=1,
                lease_expires_at=NOW + timedelta(minutes=1),
            ),
        )
        connection.commit()

        stage = "inspection eligibility filtering"
        tracked_cursor = TrackingCursor(cursor)
        inspection_store = PostgresFounderGraphJobStore(tracked_cursor, owner_id=OWNER)
        inspected = inspection_store.list_inspection_jobs(now=NOW)
        if (
            {job.brief_id for job in inspected} != {
                "job-competing", "job-terminal", "job-expiry", "job-manifest",
                "job-stage-race", "job-stage-rollback",
            }
            or tracked_cursor.last_fetch_count != 6
            or "limit %s" not in tracked_cursor.last_sql
            or "p->>'state'='failed'" not in tracked_cursor.last_sql
            or "p->>'state'='leased'" not in tracked_cursor.last_sql
        ):
            raise AssertionError("inspection query did not filter ineligible rows in PostgreSQL")
        connection.commit()

        stage = "database-limited inspection"
        seed_jobs(cursor, *(job_record(f"inspection-{index:02d}") for index in range(25)))
        connection.commit()
        inspected = inspection_store.list_inspection_jobs(now=NOW)
        if len(inspected) != 20 or tracked_cursor.last_fetch_count != 20:
            raise AssertionError("inspection query did not cap rows in PostgreSQL")
        connection.commit()

        stage = "ready candidate prioritizes prepared work"
        ready_brief_id = "prepared-after-unsubmitted"
        seed_jobs(
            cursor,
            *(job_record(f"unsubmitted-{index:02d}") for index in range(25)),
            job_record(ready_brief_id),
        )
        ready_job_id = FounderGraphJobStore.job_id_for(OWNER, ready_brief_id)
        store.stage_candidate_manifest(
            ready_job_id,
            candidate_manifest(ready_brief_id, f"idea-{ready_brief_id}"),
            now=NOW,
        )
        connection.commit()
        ready_cursor = TrackingCursor(cursor)
        ready_store = PostgresFounderGraphJobStore(ready_cursor, owner_id=OWNER)
        ready_jobs = ready_store.list_ready_candidate_jobs(limit=20, now=NOW)
        if (
            [job.brief_id for job in ready_jobs] != [ready_brief_id]
            or ready_cursor.last_fetch_count != 1
            or "p->>'state'='pending'" not in ready_cursor.last_sql
            or "p->>'candidate_payloads_json' is not null" not in ready_cursor.last_sql
            or "p->>'candidate_manifest_json' is not null" not in ready_cursor.last_sql
            or "limit %s" not in ready_cursor.last_sql
        ):
            raise AssertionError("ready candidate query was filled by unsubmitted jobs")
        connection.commit()

        stage = "competing claims"
        job_id = FounderGraphJobStore.job_id_for(OWNER, "job-competing")
        barrier = Barrier(3)

        def competing_claim(worker_id: str):
            other_connection, other_cursor, store = connect_store(port)
            try:
                barrier.wait(timeout=10)
                result = store.claim_specific(job_id, worker_id=worker_id, now=NOW)
                other_connection.commit()
                return result
            except Exception:
                other_connection.rollback()
                raise
            finally:
                other_connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(competing_claim, "synthetic-worker-a"),
                pool.submit(competing_claim, "synthetic-worker-b"),
            ]
            barrier.wait(timeout=10)
            claims = [future.result(timeout=20) for future in futures]
        if sum(claim is not None for claim in claims) != 1:
            raise AssertionError("competing claims did not produce exactly one lease")
        cursor.execute(
            "SELECT count(*) FROM nebula_graph.aggregate_snapshots s "
            "JOIN nebula_graph.base_nodes b ON b.element_id=s.element_id "
            "WHERE b.record->'properties'->>'owner_id'=%s "
            "AND b.record->'properties'->>'id'=%s",
            (OWNER, job_id),
        )
        if cursor.fetchone()[0] != 1:
            raise AssertionError("competing claims appended an unexpected number of snapshots")
        connection.commit()
        stage = "staging refuses an already leased job"
        try:
            store.stage_candidate_manifest(
                job_id,
                candidate_manifest("job-competing", "idea-job-competing"),
                now=NOW,
            )
            raise AssertionError("candidate staging replaced an active lease")
        except JobLeaseError:
            connection.rollback()

        stage = "terminal job claim"
        terminal_id = FounderGraphJobStore.job_id_for(OWNER, "job-terminal")
        terminal_lease = store.claim_specific(terminal_id, worker_id="synthetic-terminal-worker", now=NOW)
        if terminal_lease is None:
            raise AssertionError("synthetic terminal job was not claimed")
        stage = "terminal job failure"
        terminal = store.fail(terminal_id, terminal_lease.lease_token, error_code="synthetic_terminal", now=NOW)
        connection.commit()
        if terminal.state is not JobState.FAILED:
            raise AssertionError("last allowed attempt did not become terminal failed")
        stage = "staging refuses a terminal job"
        try:
            store.stage_candidate_manifest(
                terminal_id,
                candidate_manifest("job-terminal", "idea-job-terminal"),
                now=NOW,
            )
            raise AssertionError("candidate staging reopened a terminal job")
        except JobLeaseError:
            connection.rollback()
        stage = "terminal stale-token rejection"
        try:
            store.complete(terminal_id, "synthetic-stale-token", now=NOW + timedelta(seconds=1))
            raise AssertionError("stale lease token was accepted")
        except JobLeaseError:
            connection.rollback()
        stage = "terminal job re-claim rejection"
        if store.claim_specific(terminal_id, worker_id="synthetic-late-worker", now=NOW + timedelta(seconds=1)) is not None:
            raise AssertionError("terminal failed job was claimed again")
        connection.commit()

        stage = "expired lease reclamation and exhaustion"
        expiry_id = FounderGraphJobStore.job_id_for(OWNER, "job-expiry")
        first = store.claim_specific(expiry_id, worker_id="synthetic-expiry-a", lease_seconds=5, now=NOW)
        connection.commit()
        second = store.claim_specific(
            expiry_id,
            worker_id="synthetic-expiry-b",
            lease_seconds=5,
            now=NOW + timedelta(seconds=6),
        )
        connection.commit()
        if second is None or second.attempt_count != 2 or second.lease_token == first.lease_token:
            raise AssertionError("expired lease was not reclaimed with a fresh token")
        try:
            store.complete(expiry_id, first.lease_token, now=NOW + timedelta(seconds=6))
            raise AssertionError("stale lease token completed a reclaimed job")
        except JobLeaseError:
            connection.rollback()
        after_expiry = NOW + timedelta(seconds=12)
        if store.claim_specific(expiry_id, worker_id="synthetic-expiry-c", now=after_expiry) is not None:
            raise AssertionError("exhausted lease was reclaimed")
        connection.commit()
        exhausted = store.get(expiry_id)
        if exhausted is None or exhausted.state is not JobState.FAILED or exhausted.last_error_code != "attempts_exhausted":
            raise AssertionError("expired exhausted lease did not become terminal")
        connection.commit()

        stage = "candidate staging rollback"
        rollback_stage_id = FounderGraphJobStore.job_id_for(OWNER, "job-stage-rollback")
        staged_rollback = store.stage_candidate_manifest(
            rollback_stage_id,
            candidate_manifest("job-stage-rollback", "idea-job-stage-rollback"),
            now=NOW,
        )
        if staged_rollback.attempt_count != 0 or not staged_rollback.candidate_payload_persisted:
            raise AssertionError("staging changed the execution attempt or omitted its payload")
        connection.rollback()
        rolled_back_stage = store.get(rollback_stage_id)
        if (
            rolled_back_stage is None
            or rolled_back_stage.state is not JobState.PENDING
            or rolled_back_stage.attempt_count != 0
            or rolled_back_stage.candidate_payload_persisted
            or job_snapshot_count(cursor, rollback_stage_id) != 0
        ):
            raise AssertionError("rolled-back staging left a candidate payload or snapshot")
        connection.commit()

        stage = "competing candidate staging CAS"
        race_stage_id = FounderGraphJobStore.job_id_for(OWNER, "job-stage-race")
        stage_barrier = Barrier(3)

        def competing_stage(candidate_id: str):
            other_connection, other_cursor, other_store = connect_store(port)
            try:
                stage_barrier.wait(timeout=10)
                result = other_store.stage_candidate_manifest(
                    race_stage_id,
                    candidate_manifest(
                        "job-stage-race", "idea-job-stage-race", candidate_id=candidate_id,
                    ),
                    now=NOW,
                )
                other_connection.commit()
                return "saved", result.candidate_ids
            except JobConflictError:
                other_connection.rollback()
                return "conflict", None
            except Exception:
                other_connection.rollback()
                raise
            finally:
                other_connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(competing_stage, "synthetic-stage-candidate-a"),
                pool.submit(competing_stage, "synthetic-stage-candidate-b"),
            ]
            stage_barrier.wait(timeout=10)
            stage_outcomes = [future.result(timeout=20) for future in futures]
        if sorted(outcome for outcome, _candidate_ids in stage_outcomes) != ["conflict", "saved"]:
            raise AssertionError("competing staged manifests did not produce one winner and one conflict")
        raced = store.get(race_stage_id)
        if (
            raced is None
            or raced.state is not JobState.PENDING
            or raced.attempt_count != 0
            or not raced.candidate_payload_persisted
            or job_snapshot_count(cursor, race_stage_id) != 1
        ):
            raise AssertionError("candidate staging CAS consumed an attempt or appended multiple snapshots")
        raced_raw = json.dumps(read_job(cursor, race_stage_id), ensure_ascii=False)
        if "synthetic private quote text" in raced_raw:
            raise AssertionError("staging copied quote text into durable storage")
        connection.commit()

        stage = "candidate manifest staging replay, conflict, and retry"
        manifest_id = FounderGraphJobStore.job_id_for(OWNER, "job-manifest")
        manifest = candidate_manifest("job-manifest", "idea-job-manifest")
        staged = store.stage_candidate_manifest(manifest_id, manifest, now=NOW)
        if (
            staged.state is not JobState.PENDING
            or staged.attempt_count != 0
            or staged.lease_token is not None
            or not staged.candidate_payload_persisted
        ):
            raise AssertionError("candidate preparation claimed or consumed a job attempt")
        connection.commit()
        stage_count = job_snapshot_count(cursor, manifest_id)
        replay_stage = store.stage_candidate_manifest(manifest_id, manifest, now=NOW + timedelta(seconds=1))
        connection.commit()
        if replay_stage != staged or job_snapshot_count(cursor, manifest_id) != stage_count:
            raise AssertionError("same prepared candidate manifest appended another snapshot")
        too_many = candidate_manifest("job-manifest", "idea-job-manifest")
        too_many.candidates = tuple(
            candidate_manifest(
                "job-manifest", "idea-job-manifest", candidate_id=f"synthetic-candidate-{index:02d}",
            ).candidates[0]
            for index in range(65)
        )
        try:
            store.stage_candidate_manifest(manifest_id, too_many, now=NOW)
            raise AssertionError("candidate staging accepted more than 64 candidates")
        except JobStoreError as error:
            if "between 0 and 64" not in str(error):
                raise
            connection.rollback()
        bad_hash = candidate_manifest("job-manifest", "idea-job-manifest")
        bad_hash.brief_markdown_sha256 = "not-a-sha256"
        try:
            store.stage_candidate_manifest(manifest_id, bad_hash, now=NOW)
            raise AssertionError("candidate staging accepted an invalid Brief Markdown digest")
        except JobStoreError as error:
            if "Brief binding is invalid" not in str(error):
                raise
            connection.rollback()
        wrong_binding = candidate_manifest("other-brief", "idea-job-manifest")
        try:
            store.stage_candidate_manifest(manifest_id, wrong_binding, now=NOW)
            raise AssertionError("candidate staging accepted a different Brief binding")
        except JobConflictError:
            connection.rollback()
        changed = candidate_manifest(
            "job-manifest", "idea-job-manifest", candidate_id="synthetic-candidate-2",
        )
        try:
            store.stage_candidate_manifest(manifest_id, changed, now=NOW + timedelta(seconds=2))
            raise AssertionError("changed prepared candidate manifest was accepted")
        except JobConflictError:
            connection.rollback()

        # A new transaction claims the previously staged job and reads only the
        # persisted quote-free payload before execution.
        manifest_job = store.claim_specific(manifest_id, worker_id="synthetic-manifest-a", now=NOW)
        if manifest_job is None:
            raise AssertionError("staged candidate job was not claimed in the next transaction")
        if manifest_job.attempt_count != 1 or not manifest_job.candidate_payload_persisted:
            raise AssertionError("processing did not claim the prepared payload exactly once")
        payload = store.get_candidate_payloads(manifest_id, manifest_job.lease_token, now=NOW)
        if payload is None or payload.candidates[0].candidate_id != "synthetic-candidate-1":
            raise AssertionError("staged candidate payload could not be read under its lease")
        stored = read_job(cursor, manifest_id)
        serialized = json.dumps(stored, ensure_ascii=False)
        if "synthetic private quote text" in serialized:
            raise AssertionError("candidate payload copied quote text into storage")
        store.fail(manifest_id, manifest_job.lease_token, error_code="synthetic_retry", now=NOW)
        connection.commit()
        retry = store.claim_specific(
            manifest_id,
            worker_id="synthetic-manifest-b",
            now=NOW + timedelta(seconds=1),
        )
        connection.commit()
        if retry is None or retry.attempt_count != 2:
            raise AssertionError("manifest job was not retried after a partial attempt")
        retried_payload = store.get_candidate_payloads(manifest_id, retry.lease_token, now=NOW + timedelta(seconds=1))
        if retried_payload is None or retried_payload.candidate_ids != ("synthetic-candidate-1",):
            raise AssertionError("restarted worker could not reuse the persisted candidate payload")
        store.complete(manifest_id, retry.lease_token, now=NOW + timedelta(seconds=1))
        connection.commit()

        cursor.execute("SELECT count(*) FROM nebula_graph.aggregate_snapshots")
        total_snapshots = cursor.fetchone()[0]
        connection.commit()
        print(
            "isolated PostgreSQL 17 GraphJob store: PASS "
            f"(aggregate snapshots={total_snapshots}, inspection and ready-candidate limits checked)"
        )
    except Exception as exc:
        print(
            f"isolated PostgreSQL GraphJob store: FAIL ({stage}; {type(exc).__name__})",
            file=sys.stderr,
        )
        raise SystemExit(1)
    finally:
        for connection in connections:
            try:
                connection.close()
            except Exception:
                pass
        if started:
            docker("stop", CONTAINER, check=False)


if __name__ == "__main__":
    main()
