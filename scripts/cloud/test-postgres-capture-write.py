"""Synthetic PostgreSQL 17 integration check for Idea and Source capture writes.

Run with: uv run --locked --with pg8000==1.31.8 python scripts/cloud/test-postgres-capture-write.py
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Barrier
from time import sleep

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

import pg8000.dbapi
from nebula.founder_graph import EgressPolicy, MaterialKind, Provenance, Source, SourceRevision
from nebula.founder_graph_mcp_write import McpWriteError, McpWriteSurface
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_capture_write import PostgresCaptureWriteService
from nebula.founder_graph_write import InMemoryGraphWriteService


OWNER = "owner-mvp"
CONTAINER = f"nebula-capture-write-{os.getpid()}"
DOCKER = os.environ.get("NEBULA_DOCKER_CLI", "docker")
pg8000.dbapi.paramstyle = "pyformat"


def docker(*args, input_text=None, check=True):
    result = subprocess.run(
        [DOCKER, *args],
        input=input_text,
        text=True,
        capture_output=True,
        timeout=120,
    )
    if check and result.returncode:
        raise RuntimeError("isolated Docker operation failed")
    return result.stdout.strip()


def psql(sql):
    return docker(
        "exec", "-i", CONTAINER, "psql", "-X", "-U", "postgres",
        "-v", "ON_ERROR_STOP=1", "-qAt", input_text=sql,
    )


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def writer_connection(port):
    connection = pg8000.dbapi.connect(
        host="127.0.0.1", port=port, user="postgres", database="postgres", timeout=5,
    )
    cursor = connection.cursor()
    cursor.execute("SET ROLE nebula_graph_writer")
    connection.commit()
    return connection, cursor


def counts(cursor):
    cursor.execute(
        "SELECT (SELECT count(*) FROM nebula_graph.runtime_nodes),"
        "(SELECT count(*) FROM nebula_graph.runtime_relationships),"
        "(SELECT count(*) FROM nebula_graph.runtime_receipts)"
    )
    return tuple(cursor.fetchone())


def surface(cursor):
    return McpWriteSurface(PostgresCaptureWriteService(cursor, OWNER))


def capture_source(cursor, key, summary):
    return surface(cursor).call(
        "capture_source",
        {
            "url": "https://example.invalid/postgres-capture",
            "title": "Synthetic integration source",
            "summary": summary,
            "idempotency_key": key,
        },
        owner_id=OWNER,
    )


def seed_legacy_source_audit():
    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    owner_id = OWNER
    key = "archive-source-receipt"
    source_id, revision_id = "source-archive-fixture", "source-revision-archive-fixture"
    source = Source(
        owner_id=owner_id,
        id=source_id,
        title="Synthetic archived source",
        kind=MaterialKind.WEB,
        locator="https://example.invalid/archived",
        current_revision_id=revision_id,
        revision=1,
        egress_policy=EgressPolicy.LOCAL_ONLY,
        created_at=now,
        provenance=Provenance(
            actor="fixture", operation="capture_source", target_id=source_id,
            source_id=revision_id, occurred_at=now, idempotency_key=f"{key}:source",
        ),
    )
    revision = SourceRevision(
        owner_id=owner_id,
        id=revision_id,
        source_id=source_id,
        content="Synthetic archived summary.",
        locator=source.locator,
        revision=1,
        egress_policy=source.egress_policy,
        retrieved_at=now,
        provenance=Provenance(
            actor="fixture", operation="capture_source", target_id=revision_id,
            source_id=revision_id, occurred_at=now, idempotency_key=f"{key}:revision",
        ),
    )
    engine = InMemoryGraphWriteService(owner_id)
    receipt = engine.capture_source(source, revision, idempotency_key=key, actor="fixture")
    audit = engine.audit_events()[0]
    records = []
    for node in engine.nodes():
        label = {"source": "Source", "source_revision": "SourceRevision", "content_chunk": "ContentChunk"}[
            node.node_type.value
        ]
        records.append({
            "element_id": f"archive:{node.id}",
            "record_type": "node",
            "labels": [label],
            "properties": node_properties(node),
        })
    audit_id = "audit_" + sha256(f"{owner_id}:{key}".encode()).hexdigest()[:32]
    records.append({
        "element_id": f"archive:{audit_id}",
        "record_type": "node",
        "labels": ["FounderGraphAudit"],
        "properties": {
            "id": audit_id,
            "owner_id": owner_id,
            "actor": audit.actor,
            "operation": audit.operation,
            "target_id": audit.target_id,
            "target_type": audit.target_type,
            "revision": receipt.revision,
            "idempotency_key": key,
            "payload_fingerprint": audit.payload_fingerprint,
            "source_revision_id": receipt.source_revision_id,
            "content_chunk_ids": list(receipt.content_chunk_ids),
        },
    })
    chunk_id = "nodes-1"
    raw_lines = [
        json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for record in records
    ]
    chunk_sql = (
        "INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records) VALUES("
        f"{literal(chunk_id)},'nodes',{literal(sha256(b'synthetic').hexdigest())},"
        f"{sum(len(line.encode('utf-8')) for line in raw_lines)},{len(records)});"
    )
    psql(chunk_sql)
    for record, raw in zip(records, raw_lines):
        psql(
            "INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line) VALUES("
            f"{literal(record['element_id'])},{literal(chunk_id)},{literal(raw)});"
        )
    return source, revision, key, receipt


def main():
    started = False
    connections = []
    stage = "container"
    try:
        docker(
            "run", "--rm", "-d", "--name", CONTAINER, "--label",
            "nebula.purpose=postgres-capture-write-test",
            "-p", "127.0.0.1::5432",
            "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
            "postgres:17-alpine",
        )
        started = True
        for _ in range(60):
            ready = docker(
                "exec", CONTAINER, "pg_isready", "-h", "127.0.0.1", "-U", "postgres",
                check=False,
            )
            if "accepting connections" in ready:
                break
            sleep(0.5)
        else:
            raise RuntimeError("isolated PostgreSQL readiness failed")

        stage = "schema"
        psql("CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN; CREATE ROLE service_role NOLOGIN;")
        for name in ("graph-store.sql", "graph-reader.sql", "graph-runtime.sql"):
            psql((ROOT / "scripts" / "cloud" / name).read_text(encoding="utf-8"))
        psql("""
            CREATE FUNCTION nebula_graph.reject_capture_receipt() RETURNS trigger
            LANGUAGE plpgsql AS $test$
            BEGIN
              IF NEW.idempotency_key = 'force-rollback' THEN
                RAISE EXCEPTION 'synthetic receipt failure';
              END IF;
              RETURN NEW;
            END
            $test$;
            CREATE TRIGGER reject_capture_receipt BEFORE INSERT ON nebula_graph.runtime_receipts
            FOR EACH ROW EXECUTE FUNCTION nebula_graph.reject_capture_receipt();
        """)
        port = int(docker("port", CONTAINER, "5432/tcp").splitlines()[0].rsplit(":", 1)[1])

        stage = "capture and replay"
        connection, cursor = writer_connection(port)
        connections.append(connection)
        first = capture_source(cursor, "source-integration", "A synthetic source summary.")
        connection.commit()
        before = counts(cursor)
        replay = capture_source(cursor, "source-integration", "A synthetic source summary.")
        if not replay.replayed or replay.content_chunk_ids != first.content_chunk_ids:
            raise AssertionError("source receipt was not replayed with its chunk references")
        connection.commit()
        if counts(cursor) != before:
            raise AssertionError("source replay appended new records")

        idea = surface(cursor).call(
            "capture_idea",
            {
                "title": "Synthetic integration idea",
                "summary": "Synthetic idea summary.",
                "source_text": "Synthetic idea source text.",
                "idempotency_key": "idea-integration",
            },
            owner_id=OWNER,
        )
        connection.commit()
        before_idea_replay = counts(cursor)
        cursor.execute("""
            SELECT count(*) FROM nebula_graph.read_relationships edge
            JOIN nebula_graph.read_nodes revision ON revision.element_id = edge.source_element_id
            JOIN nebula_graph.read_nodes chunk ON chunk.element_id = edge.target_element_id
            WHERE edge.record->>'type' = 'HAS_CHUNK'
              AND revision.record->'properties'->>'id' = %s
              AND chunk.record->'properties'->>'id' = ANY(%s::text[])
              AND edge.record->'properties'->>'owner_id' = %s
        """, (idea.source_revision_id, list(idea.content_chunk_ids), OWNER))
        if cursor.fetchone()[0] != len(idea.content_chunk_ids) or not idea.content_chunk_ids:
            raise AssertionError("captured Idea has no verifiable source-to-chunk lineage")
        idea_replay = surface(cursor).call(
            "capture_idea",
            {
                "title": "Synthetic integration idea",
                "summary": "Synthetic idea summary.",
                "source_text": "Synthetic idea source text.",
                "idempotency_key": "idea-integration",
            },
            owner_id=OWNER,
        )
        if not idea_replay.replayed or idea_replay.content_chunk_ids != idea.content_chunk_ids:
            raise AssertionError("Idea receipt was not replayed with its chunk references")
        connection.commit()
        if counts(cursor) != before_idea_replay:
            raise AssertionError("Idea replay appended new records")
        try:
            surface(cursor).call(
                "capture_idea",
                {
                    "title": "Different idea",
                    "summary": "Changed payload.",
                    "source_text": "Synthetic idea source text.",
                    "idempotency_key": "idea-integration",
                },
                owner_id=OWNER,
            )
            raise AssertionError("owner-wide idempotency conflict was accepted")
        except McpWriteError as error:
            if error.code != "idempotency_conflict":
                raise AssertionError("idempotency conflict returned the wrong safe error")
        connection.rollback()
        if counts(cursor) != before_idea_replay:
            raise AssertionError("conflicting replay changed runtime rows")

        stage = "imported audit replay"
        legacy_source, legacy_revision, legacy_key, legacy_receipt = seed_legacy_source_audit()
        before_legacy = counts(cursor)
        imported_replay = PostgresCaptureWriteService(cursor, OWNER).capture_source(
            legacy_source, legacy_revision, idempotency_key=legacy_key, actor="fixture",
        )
        if (
            not imported_replay.replayed
            or imported_replay.source_revision_id != legacy_receipt.source_revision_id
            or imported_replay.content_chunk_ids != legacy_receipt.content_chunk_ids
        ):
            raise AssertionError("imported capture audit omitted source-chain references")
        connection.commit()
        if counts(cursor) != before_legacy:
            raise AssertionError("imported receipt replay appended runtime rows")

        stage = "same-key concurrent retry"
        gate = Barrier(2)

        def concurrent_capture():
            local_connection, local_cursor = writer_connection(port)
            try:
                gate.wait(timeout=10)
                receipt = capture_source(local_cursor, "source-concurrent", "Same synthetic summary.")
                local_connection.commit()
                return receipt.replayed
            finally:
                local_connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _index: concurrent_capture(), range(2)))
        if sorted(outcomes) != [False, True]:
            raise AssertionError("same-key writers did not converge to one append and one replay")

        stage = "savepoint rollback"
        before_failure = counts(cursor)
        try:
            capture_source(cursor, "force-rollback", "Synthetic rollback summary.")
            raise AssertionError("synthetic receipt failure was not observed")
        except McpWriteError as error:
            if error.code != "invalid_input":
                raise AssertionError("synthetic database failure returned the wrong safe error")
            connection.commit()
        if counts(cursor) != before_failure:
            raise AssertionError("failed capture left a partial append")

        stage = "READ COMMITTED guard"
        connection.rollback()
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        try:
            capture_source(cursor, "repeatable-read-rejected", "Synthetic isolation summary.")
            raise AssertionError("repeatable-read writer was accepted")
        except McpWriteError as error:
            if error.code != "invalid_input":
                raise AssertionError("isolation guard returned the wrong safe error")
            connection.rollback()

        final_counts = counts(cursor)
        print(
            "PASS: synthetic Postgres 17 capture checks; "
            f"runtime nodes={final_counts[0]}, relationships={final_counts[1]}, receipts={final_counts[2]}"
        )
        return 0
    except Exception as error:
        error_code = getattr(error, "code", None)
        detail = f" ({type(error).__name__}{':' + str(error_code) if error_code else ''})"
        print(f"FAILED: {stage}{detail}")
        return 1
    finally:
        for connection in connections:
            try:
                connection.close()
            except Exception:
                pass
        if started:
            docker("rm", "-f", CONTAINER, check=False)


if __name__ == "__main__":
    raise SystemExit(main())
