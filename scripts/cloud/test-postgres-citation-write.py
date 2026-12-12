"""Synthetic PostgreSQL 17 integration check for Claim and Evidence writes.

Run with: uv run --locked --with pg8000==1.31.8 python scripts/cloud/test-postgres-citation-write.py
"""
from __future__ import annotations

from datetime import datetime, timezone
from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
from time import sleep

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

import pg8000.dbapi
from nebula.founder_graph import (
    Claim,
    EgressPolicy,
    MaterialKind,
    Provenance,
    Source,
    SourceRevision,
    Status,
    build_content_chunks,
)
from nebula.founder_graph_mcp_write import McpWriteSurface
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_capture_write import PostgresCaptureWriteService
from nebula.founder_graph_postgres_citation_write import PostgresCitationWriteService
from nebula.founder_graph_postgres_asset_write import _runtime_element_id
from nebula.founder_graph_postgres_write_common import runtime_node_record
from nebula.founder_graph_write import (
    GraphWriteError,
    GraphWriteNotFoundError,
    IdempotencyConflictError,
    RevisionConflictError,
)


OWNER = "owner-mvp"
CONTAINER = f"nebula-citation-write-{os.getpid()}"
DOCKER = os.environ.get("NEBULA_DOCKER_CLI", "docker")
BODY = "Synthetic private source body; it must stay out of Evidence and MCP receipts."
URL = "https://example.test/synthetic-private-source"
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


def citation_surface(cursor):
    return McpWriteSurface(PostgresCitationWriteService(cursor, OWNER))


def seed_old_revision(cursor):
    source = Source(
        owner_id=OWNER,
        id="citation-old-source",
        title="Synthetic old revision source",
        kind=MaterialKind.WEB,
        locator=URL,
        current_revision_id="citation-current-revision",
        revision=2,
        egress_policy=EgressPolicy.LOCAL_ONLY,
        provenance=Provenance(
            actor="fixture", operation="capture_source", target_id="citation-old-source",
            source_id="citation-current-revision", idempotency_key="citation-old-source-provenance",
        ),
    )
    old_revision = SourceRevision(
        owner_id=OWNER,
        id="citation-old-revision",
        source_id=source.id,
        content=BODY,
        locator=URL,
        revision=1,
        status=Status.SUPERSEDED,
        egress_policy=EgressPolicy.LOCAL_ONLY,
        provenance=Provenance(
            actor="fixture", operation="capture_source", target_id="citation-old-revision",
            source_id="citation-old-revision", idempotency_key="citation-old-revision-provenance",
        ),
    )
    current_revision = SourceRevision(
        owner_id=OWNER,
        id="citation-current-revision",
        source_id=source.id,
        content="Synthetic current revision summary.",
        locator=URL,
        revision=2,
        supersedes_id=old_revision.id,
        egress_policy=EgressPolicy.LOCAL_ONLY,
        provenance=Provenance(
            actor="fixture", operation="capture_source", target_id="citation-current-revision",
            source_id="citation-current-revision", idempotency_key="citation-current-revision-provenance",
        ),
    )
    nodes = [
        source,
        old_revision,
        current_revision,
        *build_content_chunks(old_revision, operation="capture_source"),
        *build_content_chunks(current_revision, operation="capture_source"),
    ]
    element_by_id = {}
    for node in nodes:
        label = {
            "source": "Source",
            "source_revision": "SourceRevision",
            "content_chunk": "ContentChunk",
        }[node.node_type.value]
        record = runtime_node_record(OWNER, node.id, (label,), node_properties(node))
        element_by_id[node.id] = record["element_id"]
        cursor.execute(
            "INSERT INTO nebula_graph.runtime_nodes(element_id,record) VALUES(%s,%s::jsonb)",
            (record["element_id"], json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
        )

    edges = [
        (source.id, "HAS_SOURCE_REVISION", old_revision.id),
        (source.id, "HAS_SOURCE_REVISION", current_revision.id),
        (source.id, "CURRENT_SOURCE_REVISION", current_revision.id),
    ]
    for revision in (old_revision, current_revision):
        edges.extend(
            (revision.id, "HAS_CHUNK", chunk.id)
            for chunk in build_content_chunks(revision, operation="capture_source")
        )
    for source_id, relation_type, target_id in edges:
        relation_id = _runtime_element_id(
            "relationship", OWNER, f"{relation_type}:{source_id}:{target_id}",
        )
        record = {
            "element_id": relation_id,
            "record_type": "relationship",
            "type": relation_type,
            "start_node_element_id": element_by_id[source_id],
            "end_node_element_id": element_by_id[target_id],
            "properties": {"id": relation_id, "owner_id": OWNER},
        }
        cursor.execute(
            "INSERT INTO nebula_graph.runtime_relationships(element_id,record) VALUES(%s,%s::jsonb)",
            (relation_id, json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
        )
    return build_content_chunks(old_revision, operation="capture_source")[0].id


def main():
    started = False
    connections = []
    stage = "container"
    try:
        docker(
            "run", "--rm", "-d", "--name", CONTAINER, "--label",
            "nebula.purpose=postgres-citation-write-test",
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
        port = int(docker("port", CONTAINER, "5432/tcp").splitlines()[0].rsplit(":", 1)[1])
        connection, cursor = writer_connection(port)
        connections.append(connection)

        stage = "synthetic Source capture"
        source_receipt = McpWriteSurface(PostgresCaptureWriteService(cursor, OWNER)).call(
            "capture_source",
            {"url": URL, "title": "Synthetic private source", "summary": BODY, "idempotency_key": "citation-source"},
            owner_id=OWNER,
        )
        connection.commit()

        stage = "Claim append and replay"
        claim_args = {
            "text": "Synthetic shareable claim.",
            "confidence": 0.9,
            "egress_policy": EgressPolicy.SHAREABLE.value,
            "idempotency_key": "citation-claim",
        }
        claim_receipt = citation_surface(cursor).call("append_claim", claim_args, owner_id=OWNER)
        connection.commit()
        before_claim_replay = counts(cursor)
        claim_replay = citation_surface(cursor).call("append_claim", claim_args, owner_id=OWNER)
        connection.commit()
        if not claim_replay.replayed or claim_replay.target_id != claim_receipt.target_id:
            raise AssertionError("Claim retry did not replay its durable receipt")
        if counts(cursor) != before_claim_replay:
            raise AssertionError("Claim retry appended duplicate runtime records")

        stage = "Evidence append and replay"
        writer = PostgresCitationWriteService(cursor, OWNER)
        evidence_args = {
            "claim_id": claim_receipt.target_id,
            "content_chunk_id": source_receipt.content_chunk_ids[0],
            "polarity": "supports",
            "egress_policy": EgressPolicy.SHAREABLE.value,
            "idempotency_key": "citation-evidence",
        }
        evidence_receipt = writer.capture_evidence(**evidence_args)
        connection.commit()
        before_evidence_replay = counts(cursor)
        evidence_replay = PostgresCitationWriteService(cursor, OWNER).capture_evidence(**evidence_args)
        connection.commit()
        if not evidence_replay.replayed or evidence_replay.target_id != evidence_receipt.target_id:
            raise AssertionError("Evidence retry did not replay its durable receipt")
        if counts(cursor) != before_evidence_replay:
            raise AssertionError("Evidence retry appended duplicate runtime records")

        cursor.execute(
            "SELECT record::text FROM nebula_graph.read_nodes "
            "WHERE record->'properties'->>'owner_id'=%s AND record->'properties'->>'id'=%s",
            (OWNER, evidence_receipt.target_id),
        )
        evidence_record = json.loads(cursor.fetchone()[0])
        evidence_payload = json.loads(evidence_record["properties"]["payload_json"])
        if evidence_payload["excerpt"] != "" or BODY in json.dumps((evidence_record, asdict(evidence_receipt))):
            raise AssertionError("Evidence write copied private Source text into its output record")

        stage = "changed payload and dependency rejection"
        before_rejection = counts(cursor)
        try:
            PostgresCitationWriteService(cursor, OWNER).capture_evidence(
                evidence_args["claim_id"],
                evidence_args["content_chunk_id"],
                polarity="contradicts",
                egress_policy=EgressPolicy.SHAREABLE,
                idempotency_key=evidence_args["idempotency_key"],
            )
            raise AssertionError("changed Evidence payload was accepted")
        except IdempotencyConflictError:
            connection.commit()
        for claim_id, chunk_id, key in (
            ("missing-claim", evidence_args["content_chunk_id"], "missing-claim"),
            (evidence_args["claim_id"], "missing-chunk", "missing-chunk"),
        ):
            try:
                PostgresCitationWriteService(cursor, OWNER).capture_evidence(
                    claim_id, chunk_id, idempotency_key=key,
                )
                raise AssertionError("missing Evidence dependency was accepted")
            except GraphWriteNotFoundError:
                connection.commit()

        private_claim = Claim(owner_id=OWNER, id="citation-private-claim", text="Synthetic local-only claim")
        PostgresCitationWriteService(cursor, OWNER).put_node(
            private_claim, idempotency_key="citation-private-claim", operation="append_claim",
        )
        connection.commit()
        try:
            PostgresCitationWriteService(cursor, OWNER).capture_evidence(
                private_claim.id,
                evidence_args["content_chunk_id"],
                egress_policy=EgressPolicy.SHAREABLE,
                idempotency_key="private-claim-evidence",
            )
            raise AssertionError("shareable Evidence accepted a local-only Claim")
        except GraphWriteError as error:
            if "shareable Evidence" not in str(error):
                raise
            connection.commit()

        old_chunk_id = seed_old_revision(cursor)
        connection.commit()
        try:
            PostgresCitationWriteService(cursor, OWNER).capture_evidence(
                evidence_args["claim_id"], old_chunk_id, idempotency_key="old-source-evidence",
            )
            raise AssertionError("Evidence accepted a superseded SourceRevision")
        except GraphWriteNotFoundError:
            connection.commit()
        if counts(cursor) == before_rejection:
            raise AssertionError("dependency fixtures unexpectedly produced no writes")

        stage = "savepoint rollback after partial insert"
        psql("""
CREATE FUNCTION nebula_graph.reject_test_evidence_edge() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.record->>'type'='EVIDENCE_FROM' THEN
    RAISE EXCEPTION 'synthetic citation edge failure' USING ERRCODE='23514';
  END IF;
  RETURN NEW;
END
$$;
CREATE TRIGGER reject_test_evidence_edge
BEFORE INSERT ON nebula_graph.runtime_relationships
FOR EACH ROW EXECUTE FUNCTION nebula_graph.reject_test_evidence_edge();
""")
        before_rollback = counts(cursor)
        try:
            PostgresCitationWriteService(cursor, OWNER).capture_evidence(
                evidence_args["claim_id"],
                evidence_args["content_chunk_id"],
                idempotency_key="rollback-evidence",
            )
            raise AssertionError("synthetic relationship failure did not abort the Evidence write")
        except GraphWriteError:
            connection.commit()
        if counts(cursor) != before_rollback:
            raise AssertionError("savepoint left a partial Evidence node, audit, or receipt")
        connection.commit()
        psql(
            "DROP TRIGGER reject_test_evidence_edge ON nebula_graph.runtime_relationships; "
            "DROP FUNCTION nebula_graph.reject_test_evidence_edge();"
        )

        stage = "expected revision fencing"
        try:
            PostgresCitationWriteService(cursor, OWNER).put_node(
                Claim(owner_id=OWNER, id="citation-cas", text="Synthetic CAS claim"),
                expected_revision=1,
                idempotency_key="citation-cas",
                operation="append_claim",
            )
            raise AssertionError("new Claim accepted a nonzero expected revision")
        except RevisionConflictError:
            connection.commit()

        print(
            "isolated PostgreSQL 17 citation writer: PASS "
            "(Claim/Evidence replay, changed payload, missing/private/old dependencies, CAS, savepoint rollback)"
        )
    except Exception as exc:
        print(
            f"isolated PostgreSQL citation writer: FAIL ({stage}; {type(exc).__name__})",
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
