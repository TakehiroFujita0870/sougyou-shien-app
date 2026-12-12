"""Synthetic PostgreSQL 17 integration check for append-only Idea writes.

Run with: uv run --locked --with pg8000==1.31.8 python scripts/cloud/test-postgres-idea-write.py
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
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
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_neo4j_idea import decode_persisted_idea
from nebula.founder_graph_postgres_idea_write import PostgresIdeaWriteService
from nebula.founder_graph_write import GraphWriteError, GraphWriteNotFoundError, RevisionConflictError


OWNER = "owner-mvp"
CONTAINER = f"nebula-idea-write-{os.getpid()}"
DOCKER = os.environ.get("NEBULA_DOCKER_CLI", "docker")
IDEAS = (
    "idea-edit",
    "idea-description",
    "idea-lifecycle",
    "idea-cas",
    "idea-rollback",
)
pg8000.dbapi.paramstyle = "pyformat"


def docker(*args, input_text=None, check=True):
    result = subprocess.run(
        [DOCKER, *args], input=input_text, text=True, capture_output=True, timeout=120,
    )
    if check and result.returncode:
        detail = result.stderr.strip().splitlines()
        summary = " | ".join(detail[-3:])
        raise RuntimeError("isolated Docker operation failed" + (f": {summary}" if summary else ""))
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


def seed_records():
    records = []
    for identity in IDEAS:
        idea = Idea(
            id=identity,
            owner_id=OWNER,
            title="Synthetic integration Idea",
            summary="Synthetic prior summary",
            description="Synthetic original description",
            source_text=f"Synthetic source for {identity}",
            status=Status.ACTIVE,
            egress_policy=EgressPolicy.LOCAL_ONLY,
        )
        records.append({
            "element_id": f"archive:{identity}",
            "record_type": "node",
            "labels": ["Idea", "FounderGraphSearchable"],
            "properties": node_properties(idea),
        })
    # Keep unrelated source and Markdown projection markers in the same owner
    # graph so the write check can assert that lifecycle commands leave them alone.
    records.extend((
        {
            "element_id": "archive:source-marker",
            "record_type": "node",
            "labels": ["Source"],
            "properties": {
                "id": "source-marker", "owner_id": OWNER, "node_type": "source",
                "title": "Synthetic source marker", "content": "source stays untouched",
            },
        },
        {
            "element_id": "archive:markdown-brief-marker",
            "record_type": "node",
            "labels": ["IdeaBriefVersion"],
            "properties": {
                "id": "markdown-brief-marker", "owner_id": OWNER,
                "node_type": "idea_brief_version", "report_markdown": "# Keep this synthetic brief",
            },
        },
    ))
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
        "(SELECT count(*) FROM nebula_graph.runtime_receipts)"
    )
    return tuple(cursor.fetchone())


def read_idea(cursor, identity: str) -> Idea:
    cursor.execute(
        "SELECT n.element_id,n.record::text FROM nebula_graph.read_nodes n "
        "WHERE n.record->'properties'->>'owner_id'=%s "
        "AND n.record->'properties'->>'id'=%s ORDER BY n.element_id",
        (OWNER, identity),
    )
    rows = cursor.fetchall()
    if len(rows) != 1:
        raise AssertionError("expected one visible synthetic Idea")
    raw = rows[0][1]
    record = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    properties = record["properties"]
    return decode_persisted_idea({
        "id": properties["id"],
        "owner_id": properties["owner_id"],
        "node_type": properties["node_type"],
        "revision": properties["revision"],
        "payload_json": properties["payload_json"],
    }, owner_id=OWNER)


def assert_preserved_markers(cursor):
    cursor.execute(
        "SELECT count(*) FROM nebula_graph.read_nodes WHERE element_id=%s "
        "AND record->'properties'->>'owner_id'=%s "
        "AND record->'properties'->>'report_markdown'=%s",
        ("archive:markdown-brief-marker", OWNER, "# Keep this synthetic brief"),
    )
    if cursor.fetchone()[0] != 1:
        raise AssertionError("Idea write changed the synthetic Markdown Brief marker")
    cursor.execute(
        "SELECT count(*) FROM nebula_graph.read_nodes WHERE element_id=%s "
        "AND record->'properties'->>'owner_id'=%s "
        "AND record->'properties'->>'content'=%s",
        ("archive:source-marker", OWNER, "source stays untouched"),
    )
    if cursor.fetchone()[0] != 1:
        raise AssertionError("Idea write changed the synthetic Source marker")


def main():
    started = False
    connections = []
    stage = "container"
    try:
        docker(
            "run", "--rm", "-d", "--name", CONTAINER, "--label",
            "nebula.purpose=postgres-idea-write-test",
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

        stage = "schema and synthetic seed"
        psql("CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN; CREATE ROLE service_role NOLOGIN;")
        for name in (
            "graph-store.sql",
            "graph-reader.sql",
            "graph-runtime.sql",
            "graph-aggregate.sql",
            "graph-runtime-integrity.sql",
        ):
            psql((ROOT / "scripts" / "cloud" / name).read_text(encoding="utf-8"))
        seed_records()
        port = int(docker("port", CONTAINER, "5432/tcp").splitlines()[0].rsplit(":", 1)[1])
        connection, cursor = writer_connection(port)
        connections.append(connection)

        stage = "edit, summary preservation, and receipt replay"
        original = read_idea(cursor, "idea-edit")
        connection.commit()
        first = PostgresIdeaWriteService(cursor, OWNER).revise_idea(
            idea_id=original.id,
            title="Corrected synthetic title",
            description=original.description,
            expected_revision=original.revision,
            idempotency_key="idea-edit-same-description",
        )
        connection.commit()
        revised = read_idea(cursor, first.target_id)
        if revised.summary != original.summary or revised.source_text != original.source_text:
            raise AssertionError("title-only edit did not preserve summary and source text")
        if revised.supersedes_id != original.id or revised.revision != original.revision + 1:
            raise AssertionError("edit did not append a direct immutable successor")
        connection.commit()
        first_counts = counts(cursor)
        connection.commit()
        replay = PostgresIdeaWriteService(cursor, OWNER).revise_idea(
            idea_id=original.id,
            title="Corrected synthetic title",
            description=original.description,
            expected_revision=original.revision,
            idempotency_key="idea-edit-same-description",
        )
        if not replay.replayed or replay.target_id != first.target_id or counts(cursor) != first_counts:
            raise AssertionError("runtime receipt replay appended another Idea delta")
        connection.commit()

        stage = "imported audit replay"
        psql(
            "DELETE FROM nebula_graph.runtime_receipts WHERE owner_id="
            f"{literal(OWNER)} AND idempotency_key='idea-edit-same-description';"
        )
        after_receipt_removal = counts(cursor)
        connection.commit()
        imported_replay = PostgresIdeaWriteService(cursor, OWNER).revise_idea(
            idea_id=original.id,
            title="Corrected synthetic title",
            description=original.description,
            expected_revision=original.revision,
            idempotency_key="idea-edit-same-description",
        )
        if not imported_replay.replayed or imported_replay.target_id != first.target_id:
            raise AssertionError("imported audit did not replay the matching edit")
        if counts(cursor) != after_receipt_removal:
            raise AssertionError("imported audit replay appended a runtime delta")
        connection.commit()

        stage = "description edit clears successor summary"
        description_original = read_idea(cursor, "idea-description")
        connection.commit()
        changed = PostgresIdeaWriteService(cursor, OWNER).revise_idea(
            idea_id=description_original.id,
            title=description_original.title,
            description="Changed synthetic description",
            expected_revision=description_original.revision,
            idempotency_key="idea-description-change",
        )
        connection.commit()
        changed_idea = read_idea(cursor, changed.target_id)
        if changed_idea.summary or changed_idea.source_text != description_original.source_text:
            raise AssertionError("description edit retained a stale summary or changed source text")
        if read_idea(cursor, description_original.id).summary != description_original.summary:
            raise AssertionError("description edit changed the immutable predecessor")
        connection.commit()

        stage = "archive and restore lifecycle"
        lifecycle = read_idea(cursor, "idea-lifecycle")
        connection.commit()
        archived = PostgresIdeaWriteService(cursor, OWNER).archive_idea(
            lifecycle.id, expected_revision=lifecycle.revision, idempotency_key="idea-archive",
        )
        connection.commit()
        archived_idea = read_idea(cursor, archived.target_id)
        if archived_idea.status is not Status.ARCHIVED or archived_idea.source_text != lifecycle.source_text:
            raise AssertionError("archive did not preserve the immutable Idea content")
        connection.commit()
        restored = PostgresIdeaWriteService(cursor, OWNER).restore_idea(
            archived.target_id, expected_revision=archived.revision, idempotency_key="idea-restore",
        )
        connection.commit()
        if read_idea(cursor, restored.target_id).status is not Status.ACTIVE:
            raise AssertionError("restore did not return the Idea to its prior active status")
        if read_idea(cursor, archived.target_id).status is not Status.ARCHIVED:
            raise AssertionError("restore changed the immutable archived revision")
        connection.commit()
        before_invalid_restore = counts(cursor)
        connection.commit()
        try:
            PostgresIdeaWriteService(cursor, OWNER).restore_idea(
                restored.target_id,
                expected_revision=restored.revision,
                idempotency_key="restore-active-idea",
            )
            raise AssertionError("restore accepted an active current Idea")
        except GraphWriteNotFoundError:
            connection.commit()
        if counts(cursor) != before_invalid_restore:
            raise AssertionError("invalid restore appended an Idea revision")
        connection.commit()

        stage = "parallel expected-revision compare-and-swap"
        before_parallel = counts(cursor)
        connection.commit()
        barrier = Barrier(3)

        def competing_edit(key: str, title: str):
            other_connection, other_cursor = writer_connection(port)
            try:
                barrier.wait(timeout=10)
                receipt = PostgresIdeaWriteService(other_cursor, OWNER).revise_idea(
                    idea_id="idea-cas",
                    title=title,
                    description="Synthetic original description",
                    expected_revision=0,
                    idempotency_key=key,
                )
                other_connection.commit()
                return "saved", receipt.target_id
            except RevisionConflictError:
                other_connection.rollback()
                return "conflict", None
            finally:
                other_connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(competing_edit, "idea-cas-a", "CAS contender A"),
                pool.submit(competing_edit, "idea-cas-b", "CAS contender B"),
            ]
            barrier.wait(timeout=10)
            outcomes = [future.result(timeout=30) for future in futures]
        if sorted(result for result, _ in outcomes) != ["conflict", "saved"]:
            raise AssertionError("parallel same-revision Idea writes did not yield one save and one conflict")
        if counts(cursor) != (before_parallel[0] + 2, before_parallel[1] + 1, before_parallel[2] + 1):
            raise AssertionError("parallel compare-and-swap appended an unexpected number of records")
        connection.commit()

        stage = "savepoint rollback after relationship insert failure"
        psql("""
            CREATE FUNCTION nebula_graph.reject_idea_supersedes() RETURNS trigger
            LANGUAGE plpgsql AS $test$
            BEGIN
              IF NEW.record->>'type' = 'SUPERSEDES' THEN
                RAISE EXCEPTION 'synthetic Idea relationship failure';
              END IF;
              RETURN NEW;
            END
            $test$;
            CREATE TRIGGER reject_idea_supersedes
              BEFORE INSERT ON nebula_graph.runtime_relationships
              FOR EACH ROW EXECUTE FUNCTION nebula_graph.reject_idea_supersedes();
        """)
        before_failure = counts(cursor)
        connection.commit()
        try:
            PostgresIdeaWriteService(cursor, OWNER).revise_idea(
                idea_id="idea-rollback",
                title="Must roll back",
                description="Synthetic original description",
                expected_revision=0,
                idempotency_key="idea-rollback-failed",
            )
            raise AssertionError("synthetic relationship failure did not abort the Idea write")
        except GraphWriteError:
            connection.commit()
        if counts(cursor) != before_failure:
            raise AssertionError("failed Idea write left a partial node, relationship, or receipt")
        cursor.execute(
            "SELECT count(*) FROM nebula_graph.runtime_receipts WHERE owner_id=%s AND idempotency_key=%s",
            (OWNER, "idea-rollback-failed"),
        )
        if cursor.fetchone()[0] != 0:
            raise AssertionError("failed Idea write left an idempotency receipt")
        connection.commit()

        stage = "source and Markdown markers"
        assert_preserved_markers(cursor)
        if read_idea(cursor, "idea-edit").source_text != "Synthetic source for idea-edit":
            raise AssertionError("the original Idea source text was changed")
        final = counts(cursor)
        print(
            "isolated PostgreSQL 17 Idea writer: PASS "
            f"(runtime nodes={final[0]}, runtime relationships={final[1]}, receipts={final[2]})"
        )
    except Exception as error:
        print(f"isolated PostgreSQL Idea writer: FAIL ({stage}; {type(error).__name__}: {error})", file=sys.stderr)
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
