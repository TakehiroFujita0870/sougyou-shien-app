"""Synthetic PostgreSQL 17 integration check for durable IdeaBrief transactions.

Run with: uv run --locked --with pg8000==1.31.8 python scripts/cloud/test-postgres-brief-write.py
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from threading import Barrier
from time import sleep
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

import pg8000.dbapi
from nebula.founder_graph import EgressPolicy, Idea, Status
from nebula.founder_graph_mcp_research import (
    McpResearchCampaignSurface,
    ResearchCampaignUnavailableError,
)
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_brief_write import (
    PostgresIdeaBriefStore,
    PostgresIdeaBriefWriteService,
)
from nebula.founder_graph_write import RevisionConflictError


OWNER = "owner-mvp"
CONTAINER = f"nebula-brief-write-{os.getpid()}"
DOCKER = os.environ.get("NEBULA_DOCKER_CLI", "docker")
IDEAS = ("idea-pending", "idea-leased", "idea-unrelated", "idea-rollback")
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


def seed_ideas():
    records = []
    for identity in IDEAS:
        idea = Idea(
            id=identity,
            owner_id=OWNER,
            title="Synthetic integration Idea",
            status=Status.ACTIVE,
            egress_policy=EgressPolicy.SHAREABLE,
        )
        records.append({
            "element_id": f"archive:{identity}",
            "record_type": "node",
            "labels": ["Idea", "FounderGraphSearchable"],
            "properties": node_properties(idea),
        })
    lines = [json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")) for item in records]
    encoded = [line.encode("utf-8") for line in lines]
    chunk_id = "nodes-1"
    psql(
        "INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records) VALUES("
        f"{literal(chunk_id)},'nodes',{literal(sha256(b''.join(encoded)).hexdigest())},"
        f"{sum(len(line) + 1 for line in encoded)},{len(records)});"
    )
    for item, line in zip(records, lines):
        psql(
            "INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line) VALUES("
            f"{literal(item['element_id'])},{literal(chunk_id)},{literal(line)});"
        )


def counts(cursor):
    cursor.execute(
        "SELECT (SELECT count(*) FROM nebula_graph.runtime_nodes),"
        "(SELECT count(*) FROM nebula_graph.runtime_relationships),"
        "(SELECT count(*) FROM nebula_graph.runtime_receipts),"
        "(SELECT count(*) FROM nebula_graph.aggregate_snapshots)"
    )
    return tuple(cursor.fetchone())


def brief_count(cursor, root_id: str) -> int:
    cursor.execute(
        "SELECT count(*) FROM nebula_graph.read_nodes n "
        "WHERE n.record->'properties'->>'owner_id'=%s "
        "AND n.record->'properties'->>'idea_lineage_root_id'=%s "
        "AND (n.record->'labels') ? 'IdeaBriefVersion'",
        (OWNER, root_id),
    )
    return cursor.fetchone()[0]


def save_brief(cursor, root_id: str, expected_revision: int, key: str, prefix: str):
    arguments = {
        "idea_id": root_id,
        "idea_lineage_root_id": root_id,
        "expected_revision": expected_revision,
        "sections": [
            {"index": index, "content": f"{prefix} synthetic section {index}"}
            for index in range(8)
        ],
        "report_markdown": f"# Synthetic {prefix}",
        "change_reason": f"synthetic {prefix}",
        "egress_policy": EgressPolicy.LOCAL_ONLY.value,
        "idempotency_key": key,
    }
    writes = PostgresIdeaBriefWriteService(cursor, OWNER)
    surface = McpResearchCampaignSurface(writes, PostgresIdeaBriefStore(writes))
    return surface.call("save_idea_brief", arguments, owner_id=OWNER)


def job_record_for_brief(cursor, brief_id: str):
    cursor.execute(
        "SELECT n.element_id,n.record::text FROM nebula_graph.read_nodes n "
        "WHERE n.record->'properties'->>'owner_id'=%s "
        "AND n.record->'properties'->>'brief_id'=%s "
        "AND (n.record->'labels') ? 'FounderGraphJob' ORDER BY n.element_id",
        (OWNER, brief_id),
    )
    rows = cursor.fetchall()
    if len(rows) != 1:
        raise AssertionError("expected one visible synthetic job for the Brief")
    raw = rows[0][1]
    record = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    return rows[0][0], record


def job_snapshot_history(cursor, element_id: str):
    cursor.execute(
        "SELECT snapshot_sequence,record::text FROM nebula_graph.aggregate_snapshots "
        "WHERE element_id=%s ORDER BY snapshot_sequence",
        (element_id,),
    )
    result = []
    for sequence, raw in cursor.fetchall():
        record = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        result.append((sequence, record["properties"]))
    return result


def set_job_leased(cursor, brief_id: str):
    element_id, original = job_record_for_brief(cursor, brief_id)
    record = json.loads(json.dumps(original))
    props = record["properties"]
    if props["state"] != "pending":
        raise AssertionError("synthetic job must begin pending before lease transition")
    now = datetime.now(timezone.utc)
    props.update({
        "state": "leased",
        "attempt_count": 1,
        "lease_owner": "synthetic-worker",
        "lease_token": "synthetic-lease-token",
        "lease_expires_at": (now + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
        "updated_at": now.isoformat(timespec="microseconds").replace("+00:00", "Z"),
    })
    cursor.execute(
        "SELECT COALESCE(MAX(snapshot_sequence),0)+1 FROM nebula_graph.aggregate_snapshots WHERE element_id=%s",
        (element_id,),
    )
    sequence = cursor.fetchone()[0]
    cursor.execute(
        "INSERT INTO nebula_graph.aggregate_snapshots(element_id,snapshot_sequence,record) VALUES(%s,%s,%s)",
        (element_id, sequence, json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
    )
    return element_id


def main():
    started = False
    connections = []
    stage = "container"
    try:
        docker(
            "run", "--rm", "-d", "--name", CONTAINER, "--label",
            "nebula.purpose=postgres-brief-write-test",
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

        stage = "schema"
        psql("CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN; CREATE ROLE service_role NOLOGIN;")
        for name in (
            "graph-store.sql",
            "graph-reader.sql",
            "graph-runtime.sql",
            "graph-aggregate.sql",
            "graph-runtime-integrity.sql",
        ):
            psql((ROOT / "scripts" / "cloud" / name).read_text(encoding="utf-8"))
        seed_ideas()
        port = int(docker("port", CONTAINER, "5432/tcp").splitlines()[0].rsplit(":", 1)[1])
        connection, cursor = writer_connection(port)
        connections.append(connection)

        stage = "initial save and idempotent replay"
        first = save_brief(cursor, "idea-pending", 0, "brief-pending-v1", "pending original")
        connection.commit()
        if first.revision != 1 or first.replayed or first.candidate_processing["state"] != "pending":
            raise AssertionError("initial Brief did not persist one pending candidate job")
        before_replay = counts(cursor)
        replay = save_brief(cursor, "idea-pending", 0, "brief-pending-v1", "pending original")
        if not replay.replayed or replay.target_id != first.target_id:
            raise AssertionError("same-key Brief retry did not replay its durable receipt")
        connection.commit()
        if counts(cursor) != before_replay or brief_count(cursor, "idea-pending") != 1:
            raise AssertionError("Brief replay appended data")

        stage = "stale revision CAS"
        before_stale = counts(cursor)
        try:
            save_brief(cursor, "idea-pending", 0, "brief-pending-stale", "stale contender")
            raise AssertionError("stale Brief revision was accepted")
        except RevisionConflictError:
            connection.rollback()
        if counts(cursor) != before_stale or brief_count(cursor, "idea-pending") != 1:
            raise AssertionError("stale CAS changed Brief rows")

        stage = "concurrent revision CAS and pending-job supersession"
        unrelated = save_brief(cursor, "idea-unrelated", 0, "brief-unrelated-v1", "unrelated")
        connection.commit()
        if unrelated.revision != 1:
            raise AssertionError("unrelated synthetic Brief did not save")
        unrelated_job_id, _ = job_record_for_brief(cursor, unrelated.target_id)
        barrier = Barrier(3)

        def competing_save(key: str, prefix: str):
            other_connection, other_cursor = writer_connection(port)
            try:
                barrier.wait(timeout=10)
                receipt = save_brief(other_cursor, "idea-pending", 1, key, prefix)
                other_connection.commit()
                return "saved", receipt.target_id
            except RevisionConflictError:
                other_connection.rollback()
                return "conflict", None
            finally:
                other_connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(competing_save, "brief-cas-a", "CAS contender A"),
                pool.submit(competing_save, "brief-cas-b", "CAS contender B"),
            ]
            barrier.wait(timeout=10)
            outcomes = [future.result(timeout=20) for future in futures]
        if sorted(outcome for outcome, _ in outcomes) != ["conflict", "saved"]:
            raise AssertionError("two same-revision writers did not converge to one save and one conflict")
        latest_brief_id = next(identity for outcome, identity in outcomes if outcome == "saved")
        if brief_count(cursor, "idea-pending") != 2:
            raise AssertionError("concurrent CAS did not produce exactly one new Brief revision")
        old_job_id, old_job = job_record_for_brief(cursor, first.target_id)
        if old_job["properties"].get("state") != "superseded":
            raise AssertionError("a pending prior-version job was not superseded")
        pending_history = job_snapshot_history(cursor, old_job_id)
        if len(pending_history) != 1 or pending_history[0][1].get("state") != "superseded":
            raise AssertionError("pending job supersession was not stored as one append-only snapshot")
        latest_job_id, latest_job = job_record_for_brief(cursor, latest_brief_id)
        if latest_job["properties"].get("state") != "pending":
            raise AssertionError("the winning revision did not enqueue a new pending job")
        unrelated_current_id, unrelated_current = job_record_for_brief(cursor, unrelated.target_id)
        if unrelated_current_id != unrelated_job_id or unrelated_current["properties"].get("state") != "pending":
            raise AssertionError("saving one Idea lineage changed an unrelated pending job")
        if job_snapshot_history(cursor, unrelated_job_id):
            raise AssertionError("unrelated pending job received an aggregate snapshot")
        connection.commit()

        stage = "leased-job supersession and lease clearing"
        leased_first = save_brief(cursor, "idea-leased", 0, "brief-leased-v1", "leased original")
        connection.commit()
        leased_job_id = set_job_leased(cursor, leased_first.target_id)
        connection.commit()
        _element_id, leased_before = job_record_for_brief(cursor, leased_first.target_id)
        if leased_before["properties"].get("state") != "leased":
            raise AssertionError("synthetic lease transition was not visible through read_nodes")
        leased_second = save_brief(cursor, "idea-leased", 1, "brief-leased-v2", "leased replacement")
        connection.commit()
        _element_id, leased_after = job_record_for_brief(cursor, leased_first.target_id)
        leased_props = leased_after["properties"]
        if leased_props.get("state") != "superseded" or any(
            leased_props.get(name) is not None for name in ("lease_owner", "lease_token", "lease_expires_at")
        ):
            raise AssertionError("leased prior-version job was not superseded with its lease cleared")
        leased_history = job_snapshot_history(cursor, leased_job_id)
        if [sequence for sequence, _ in leased_history] != [1, 2] or [item.get("state") for _, item in leased_history] != ["leased", "superseded"]:
            raise AssertionError("leased job transitions were not preserved in append-only order")
        _, leased_new_job = job_record_for_brief(cursor, leased_second.target_id)
        if leased_new_job["properties"].get("state") != "pending":
            raise AssertionError("replacement Brief did not enqueue its own pending job")

        stage = "savepoint rollback after supersede insert failure"
        rollback_first = save_brief(cursor, "idea-rollback", 0, "brief-rollback-v1", "rollback original")
        connection.commit()
        psql("""
            CREATE FUNCTION nebula_graph.reject_brief_rollback() RETURNS trigger
            LANGUAGE plpgsql AS $test$
            BEGIN
              IF NEW.record->'properties'->>'idea_lineage_root_id' = 'idea-rollback'
                 AND NEW.record->'properties'->>'state' = 'superseded' THEN
                RAISE EXCEPTION 'synthetic brief snapshot failure';
              END IF;
              RETURN NEW;
            END
            $test$;
            CREATE TRIGGER reject_brief_rollback
              BEFORE INSERT ON nebula_graph.aggregate_snapshots
              FOR EACH ROW EXECUTE FUNCTION nebula_graph.reject_brief_rollback();
        """)
        before_failure = counts(cursor)
        try:
            save_brief(cursor, "idea-rollback", 1, "brief-rollback-v2", "rollback replacement")
            raise AssertionError("synthetic supersession failure did not abort the Brief save")
        except ResearchCampaignUnavailableError:
            connection.commit()
        if counts(cursor) != before_failure or brief_count(cursor, "idea-rollback") != 1:
            raise AssertionError("failed Brief save left a partial node, audit, receipt, or snapshot")
        rollback_job_id, rollback_job = job_record_for_brief(cursor, rollback_first.target_id)
        if rollback_job["properties"].get("state") != "pending" or job_snapshot_history(cursor, rollback_job_id):
            raise AssertionError("failed Brief save changed the prior pending job")
        cursor.execute(
            "SELECT count(*) FROM nebula_graph.runtime_receipts WHERE owner_id=%s AND idempotency_key=%s",
            (OWNER, "brief-rollback-v2"),
        )
        if cursor.fetchone()[0] != 0:
            raise AssertionError("failed Brief save left an idempotency receipt")

        final = counts(cursor)
        print(
            "isolated PostgreSQL 17 Brief writer: PASS "
            f"(runtime nodes={final[0]}, runtime relationships={final[1]}, "
            f"receipts={final[2]}, aggregate snapshots={final[3]})"
        )
    except Exception:
        print(f"isolated PostgreSQL Brief writer: FAIL ({stage})", file=sys.stderr)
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
