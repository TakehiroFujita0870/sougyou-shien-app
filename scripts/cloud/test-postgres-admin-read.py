"""Synthetic PostgreSQL 17 check for the GraphAdmin read/write composition.

Run with: uv run --locked --with pg8000==1.31.8 python scripts/cloud/test-postgres-admin-read.py
"""
from __future__ import annotations

import json
from hashlib import sha256
import asyncio
from contextlib import asynccontextmanager
import os
from pathlib import Path
import subprocess
import sys
import traceback
from time import sleep

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "cloud" / "python-domain-spike" / "src"))

import pg8000.dbapi
import audit_cache
from nebula.founder_graph import (
    Claim,
    EgressPolicy,
    Idea,
    MaterialKind,
    Provenance,
    Source,
)
from nebula.founder_graph_neo4j import Neo4jGraphGateway
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_admin_read import PostgresGraphAdminReadPort
from nebula.founder_graph_postgres_admin_write import PostgresGraphAdminWritePort
from nebula.founder_graph_postgres_write_common import runtime_node_record
from nebula.graph_admin_mcp import GraphAdminSurface


OWNER = "owner-mvp"
OTHER_OWNER = "another-synthetic-owner"
CONTAINER = f"nebula-admin-read-{os.getpid()}"
DOCKER = os.environ.get("NEBULA_DOCKER_CLI", "docker")
NODE_COUNT = 505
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


def connect(port, *, writer=False):
    connection = pg8000.dbapi.connect(
        host="127.0.0.1", port=port, user="postgres", database="postgres", timeout=10,
    )
    cursor = connection.cursor()
    if writer:
        cursor.execute("SET ROLE nebula_graph_writer")
        connection.commit()
    return connection, cursor


def insert_node(cursor, owner_id, node, *, extra_properties=None):
    label = Neo4jGraphGateway.label_for(node.node_type)
    properties = node_properties(node)
    if extra_properties:
        properties.update(extra_properties)
    record = runtime_node_record(owner_id, node.id, (label,), properties)
    cursor.execute(
        "INSERT INTO nebula_graph.runtime_nodes(element_id,record) VALUES(%s,%s::jsonb)",
        (record["element_id"], json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
    )


def insert_imported_internal_locks(cursor, chunk_id, locks):
    rows = []
    for element_id, label, properties in locks:
        record = {
            "element_id": element_id,
            "record_type": "node",
            "labels": [label],
            "properties": properties,
        }
        raw_line = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        rows.append((element_id, raw_line))

    chunk_bytes = ("\n".join(raw_line for _element_id, raw_line in rows) + "\n").encode("utf-8")
    cursor.execute(
        "INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records,applied) "
        "VALUES(%s,'nodes',%s,%s,%s,true)",
        (chunk_id, sha256(chunk_bytes).hexdigest(), len(chunk_bytes), len(rows)),
    )
    for element_id, raw_line in rows:
        cursor.execute(
            "INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line) VALUES(%s,%s,%s)",
            (element_id, chunk_id, raw_line),
        )


def fetch_rows(cursor):
    def run(sql, params):
        cursor.execute(sql, params)
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]
    return run


def check_audit_cache(port):
    class Database:
        @staticmethod
        @asynccontextmanager
        async def cursor_transaction(env, *, write=False):
            conn, cursor = connect(port)
            try:
                cursor.execute("SET ROLE " + ("nebula_graph_writer" if write else "nebula_graph_reader"))
                conn.commit()
                access = "READ WRITE" if write else "READ ONLY"
                cursor.execute(f"SET TRANSACTION ISOLATION LEVEL REPEATABLE READ {access}")
                yield cursor
                conn.commit()
            finally:
                conn.close()

    calls = []
    def ports(cursor, owner):
        calls.append(owner)
        surface, reader = read_surface(cursor)
        return surface.writes, reader

    def page(**options):
        return asyncio.run(audit_cache.read_page(None, options, OWNER, Database, ports))

    first = page(limit=3)
    second = page(limit=3, cursor=first["next_cursor"])
    assert len(calls) == 1 and first["snapshot_id"] == second["snapshot_id"]
    assert first["summary"] == second["summary"] and len(second["results"]) == 3
    assert not {r["id"] for r in first["results"]} & {r["id"] for r in second["results"]}
    assert page(collection="edges", limit=1)["collection"] == "edges" and len(calls) == 1
    # A cache from before typed classification endpoints must be rebuilt even
    # if the owner has not saved another record since the upgrade.
    psql("update nebula_graph.audit_projection set projection_version=1")
    page(limit=1)
    assert len(calls) == 2
    # A time boundary or any change to the graph must force canonical authorization again.
    psql("update nebula_graph.audit_projection set valid_until=now()")
    page(limit=1)
    assert len(calls) == 3
    psql("update nebula_graph.runtime_nodes set record=record where false")
    page(limit=1)
    assert len(calls) == 4
    assert psql("select has_table_privilege('anon','nebula_graph.audit_projection','select')") == "f"


def read_surface(cursor):
    reader = PostgresGraphAdminReadPort(fetch_rows(cursor), owner_id=OWNER, transaction_cursor=cursor)

    class ReadComposition:
        owner_id = OWNER

        def read_admin_inventory(self):
            return reader.inventory()

        def read_admin_legacy_relations(self):
            return reader.legacy_relations()

    return GraphAdminSurface(ReadComposition(), reader), reader


def write_surface(cursor):
    reader = PostgresGraphAdminReadPort(fetch_rows(cursor), owner_id=OWNER, transaction_cursor=cursor)
    writes = PostgresGraphAdminWritePort(cursor, owner_id=OWNER, reader=reader)
    return GraphAdminSurface(writes, reader, allow_delete=True), reader


def write_counts(cursor):
    cursor.execute(
        "SELECT (SELECT count(*) FROM nebula_graph.runtime_nodes),"
        "(SELECT count(*) FROM nebula_graph.runtime_relationships),"
        "(SELECT count(*) FROM nebula_graph.runtime_receipts),"
        "(SELECT count(*) FROM nebula_graph.aggregate_snapshots)"
    )
    return tuple(cursor.fetchone())


def source_payload(cursor):
    cursor.execute(
        "SELECT record::text FROM nebula_graph.read_nodes "
        "WHERE record->'properties'->>'owner_id'=%s AND record->'properties'->>'id'=%s",
        (OWNER, "admin-synthetic-source"),
    )
    rows = cursor.fetchall()
    if len(rows) != 1:
        raise AssertionError("expected one synthetic Source")
    raw = rows[0][0]
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    record = json.loads(raw)
    return json.loads(record["properties"]["payload_json"])


def source_record(cursor):
    cursor.execute(
        "SELECT record::text FROM nebula_graph.read_nodes "
        "WHERE record->'properties'->>'owner_id'=%s AND record->'properties'->>'id'=%s",
        (OWNER, "admin-synthetic-source"),
    )
    rows = cursor.fetchall()
    if len(rows) != 1:
        raise AssertionError("expected one synthetic Source")
    raw = rows[0][0]
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    return json.loads(raw)


def admin_call(surface, tool, arguments):
    return surface.call(tool, arguments, owner_id=OWNER)


def archive_request(surface, *, action, expected_revision, key, dry_run=True):
    snapshot = admin_call(surface, "audit_graph", {})["snapshot_id"]
    return {
        "snapshot_id": snapshot,
        "operations": [{
            "action": action,
            "node_id": "admin-synthetic-source",
            "expected_revision": expected_revision,
        }],
        "idempotency_key": key,
        "dry_run": dry_run,
    }


def main():
    started = False
    connections = []
    stage = "container"
    try:
        docker(
            "run", "--rm", "-d", "--name", CONTAINER, "--label",
            "nebula.purpose=postgres-admin-read-test",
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
            "graph-search-source-generation.sql",
            "graph-audit-cache.sql",
        ):
            psql((ROOT / "scripts" / "cloud" / name).read_text(encoding="utf-8"))
        port = int(docker("port", CONTAINER, "5432/tcp").splitlines()[0].rsplit(":", 1)[1])

        stage = "synthetic inventory seed"
        seed_connection, seed_cursor = connect(port)
        connections.append(seed_connection)
        for index in range(NODE_COUNT):
            insert_node(seed_cursor, OWNER, Claim(
                owner_id=OWNER,
                id=f"admin-synthetic-claim-{index:04d}",
                text="Synthetic shareable claim for admin inventory pagination.",
                confidence=0.85,
                egress_policy=EgressPolicy.SHAREABLE,
            ))
        synthetic = Provenance(
            actor="nebula_synthetic_fixture",
            operation="create_synthetic_fixture",
            rule_version="synthetic-fixture-v1",
        )
        source = Source(
            id="admin-synthetic-source",
            owner_id=OWNER,
            title="Synthetic admin lifecycle source",
            kind=MaterialKind.NOTE,
            locator="https://example.test/synthetic-admin-source",
            egress_policy=EgressPolicy.SHAREABLE,
            provenance=synthetic,
        )
        source_search_text = node_properties(source)["search_text"]
        insert_node(seed_cursor, OWNER, source, extra_properties={
            "search_embedding": [0.1, 0.2],
            "embedding_content_hash": sha256(source_search_text.encode("utf-8")).hexdigest(),
            "embedding_dimensions": 2,
            "embedding_model_id": "synthetic-admin-model",
            "embedding_model_revision": "synthetic-admin-revision",
        })
        insert_node(seed_cursor, OWNER, Idea(
            id="admin-synthetic-idea",
            owner_id=OWNER,
            title="Synthetic admin proposal idea",
            summary="Synthetic summary",
            description="Synthetic description",
            egress_policy=EgressPolicy.SHAREABLE,
            provenance=synthetic,
        ))
        # These lock nodes represent imported Neo4j source rows. They have no
        # logical node id, so seed them in the raw import table rather than
        # weakening the runtime_nodes identity constraints.
        insert_imported_internal_locks(seed_cursor, "nodes-900601", [
            (
                "lock:assertion-family:synthetic",
                "FounderGraphAssertionFamilyLock",
                {"owner_id": OWNER, "family_key": "synthetic-family"},
            ),
            (
                "lock:job-queue:synthetic",
                "FounderGraphJobQueueLock",
                {"owner_id": OWNER, "version": 0},
            ),
        ])
        # Add an out-of-scope owner record as the database owner. The adapter's
        # owner predicate and RLS must both keep it outside this inventory.
        foreign = runtime_node_record(OTHER_OWNER, "admin-foreign-claim", ("Claim",), node_properties(Claim(
            owner_id=OTHER_OWNER,
            id="admin-foreign-claim",
            text="Synthetic foreign-owner claim.",
            egress_policy=EgressPolicy.SHAREABLE,
        )))
        seed_cursor.execute(
            "INSERT INTO nebula_graph.runtime_nodes(element_id,record) VALUES(%s,%s::jsonb)",
            (foreign["element_id"], json.dumps(foreign, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
        )
        seed_connection.commit()
        seed_connection.close()
        connections.remove(seed_connection)

        stage = "repeatable-read audit and full inventory"
        connection, cursor = connect(port, writer=True)
        connections.append(connection)
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        surface, reader = read_surface(cursor)
        inventory, _edges = reader.inventory()
        if len(inventory) != NODE_COUNT + 2 or "admin-foreign-claim" in inventory:
            raise AssertionError("owner keyset inventory was truncated or crossed the owner boundary")
        audit = admin_call(surface, "audit_graph", {})
        if audit["summary"]["node_count"] != NODE_COUNT + 2 or audit["total"] != NODE_COUNT + 2:
            raise AssertionError("GraphAdmin audit applied the browser node ceiling")
        connection.commit()

        stage = "owner projection reuse, graph and time invalidation"
        check_audit_cache(port)

        stage = "proposal without candidate manifests"
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        surface, _reader = read_surface(cursor)
        proposal = admin_call(surface, "propose_graph_cleanup", {"manifests": []})
        if proposal["summary"]["node_count"] != NODE_COUNT + 2:
            raise AssertionError("empty cleanup proposal changed or capped the full audit")
        connection.commit()

        stage = "source cleanup dry run"
        surface, _reader = write_surface(cursor)
        counts_before_preview = write_counts(cursor)
        preview_args = archive_request(surface, action="archive", expected_revision=0,
                                       key="admin-source-archive", dry_run=True)
        preview = admin_call(surface, "apply_graph_cleanup", preview_args)
        if preview["outcome"] != "success" or preview["results"][0]["state"] != "would_archive":
            raise AssertionError("synthetic Source archive preview was not eligible")
        if write_counts(cursor) != counts_before_preview or source_payload(cursor)["status"] != "active":
            raise AssertionError("Source dry run mutated the graph")
        connection.commit()

        stage = "source archive and durable replay"
        surface, _reader = write_surface(cursor)
        apply_args = archive_request(surface, action="archive", expected_revision=0,
                                     key="admin-source-archive", dry_run=False)
        archived = admin_call(surface, "apply_graph_cleanup", apply_args)
        if archived["outcome"] != "success" or archived["results"][0]["state"] != "applied":
            raise AssertionError("synthetic Source archive did not apply")
        archived_payload = source_payload(cursor)
        if archived_payload["status"] != "archived" or archived_payload["revision"] != 1:
            raise AssertionError("Source aggregate snapshot did not expose the archived revision")
        archived_properties = source_record(cursor)["properties"]
        if any(name in archived_properties for name in (
            "search_embedding", "embedding_content_hash", "embedding_dimensions",
            "embedding_model_id", "embedding_model_revision",
        )):
            raise AssertionError("Source archive snapshot retained derived embeddings for its old status")
        connection.commit()

        before_replay = write_counts(cursor)
        surface, _reader = write_surface(cursor)
        replay = admin_call(surface, "apply_graph_cleanup", apply_args)
        if replay != {"replayed": True, "state": "complete", "idempotency_key": "admin-source-archive"}:
            raise AssertionError("cleanup retry did not return the bounded replay marker")
        if write_counts(cursor) != before_replay:
            raise AssertionError("cleanup replay appended duplicate journal, audit, receipt, or snapshot rows")
        connection.commit()

        stage = "source restore"
        surface, _reader = write_surface(cursor)
        restore_args = archive_request(surface, action="restore", expected_revision=1,
                                       key="admin-source-restore", dry_run=False)
        restored = admin_call(surface, "apply_graph_cleanup", restore_args)
        if restored["outcome"] != "success" or restored["results"][0]["state"] != "applied":
            raise AssertionError("synthetic Source restore did not apply")
        restored_payload = source_payload(cursor)
        if restored_payload["status"] != "active" or restored_payload["revision"] != 2:
            raise AssertionError("Source restore did not append its next aggregate snapshot")
        if restored_payload["title"] != "Synthetic admin lifecycle source":
            raise AssertionError("Source lifecycle changed immutable source metadata")
        restored_properties = source_record(cursor)["properties"]
        if any(name in restored_properties for name in (
            "search_embedding", "embedding_content_hash", "embedding_dimensions",
            "embedding_model_id", "embedding_model_revision",
        )):
            raise AssertionError("Source restore snapshot retained derived embeddings for its old status")
        connection.commit()

        print(
            "isolated PostgreSQL 17 GraphAdmin read/write composition: PASS "
            f"(owner inventory {NODE_COUNT + 2} > 500, audit/propose, Source dry-run/archive/restore/replay)"
        )
    except Exception as exc:
        print(
            f"isolated PostgreSQL GraphAdmin read/write composition: FAIL "
            f"({stage}; {type(exc).__name__}; {getattr(exc, 'code', '')})",
            file=sys.stderr,
        )
        traceback.print_exc()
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
