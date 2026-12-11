"""Synthetic PostgreSQL 17 integration check for the append-only Asset writer.

Run with: uv run --locked --with pg8000==1.31.8 python scripts/cloud/test-postgres-asset-write.py
"""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread
from time import sleep

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
import pg8000.dbapi
from nebula.founder_graph import Asset, EgressPolicy
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_asset_write import PostgresAssetWriteService
from nebula.founder_graph_write import (
    GraphWriteError, IdempotencyConflictError, InMemoryGraphWriteService,
    RevisionConflictError, payload_fingerprint,
)

OWNER = "owner-mvp"
CONTAINER = f"nebula-asset-write-{os.getpid()}"
DOCKER = os.environ.get("NEBULA_DOCKER_CLI", "docker")
pg8000.dbapi.paramstyle = "pyformat"


def docker(*args, input_text=None, check=True):
    result = subprocess.run(
        [DOCKER, *args], input=input_text, text=True, capture_output=True, timeout=120,
    )
    if check and result.returncode:
        raise RuntimeError("isolated Docker command failed")
    return result.stdout.strip()


def psql(sql):
    return docker("exec", "-i", CONTAINER, "psql", "-X", "-U", "postgres",
                  "-v", "ON_ERROR_STOP=1", "-qAt", input_text=sql)


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def asset(identity, name="Name", owner=OWNER):
    return Asset(owner_id=owner, id=identity, name=name, egress_policy=EgressPolicy.SHAREABLE)


def record(element_id, labels, properties):
    return {"element_id": element_id, "record_type": "node", "labels": labels, "properties": properties}


def counts(cursor):
    cursor.execute(
        "SELECT (SELECT count(*) FROM nebula_graph.runtime_nodes),"
        "(SELECT count(*) FROM nebula_graph.runtime_relationships),"
        "(SELECT count(*) FROM nebula_graph.runtime_receipts)"
    )
    return tuple(cursor.fetchone())


def seed_archive():
    imported = asset("asset-imported", "Imported")
    original = InMemoryGraphWriteService(OWNER).put_node(
        imported, idempotency_key="archive-capture", operation="capture_asset",
    )
    audit_id = "audit_" + sha256(f"{OWNER}:archive-capture".encode()).hexdigest()[:32]
    audit = {
        "id": audit_id, "owner_id": OWNER, "actor": "local-owner",
        "operation": original.operation, "target_id": original.target_id,
        "target_type": original.target_type, "revision": original.revision,
        "idempotency_key": "archive-capture",
        "payload_fingerprint": payload_fingerprint("capture_asset", imported, None, OWNER),
    }
    rows = (
        record("archive:asset-base", ["Asset"], node_properties(asset("asset-base", "Base"))),
        record("archive:asset-imported", ["Asset"], node_properties(imported)),
        record("archive:audit-imported", ["FounderGraphAudit"], audit),
    )
    chunk = "nodes-1"
    sql = (
        "INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records) "
        f"VALUES ({literal(chunk)},'nodes',{literal(sha256(b'x').hexdigest())},1,{len(rows)});"
    )
    for row in rows:
        raw = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        sql += (
            "INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line) VALUES("
            f"{literal(row['element_id'])},{literal(chunk)},{literal(raw)});"
        )
    psql(sql)


def assert_no_append(cursor, before):
    if counts(cursor) != before:
        raise AssertionError("unexpected runtime append")


def main():
    started = False
    connection = None
    stage = "container"
    try:
        docker(
            "run", "--rm", "-d", "--name", CONTAINER, "--label",
            "nebula.purpose=postgres-asset-write-test",
            "-p", "127.0.0.1::5432", "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
            "postgres:17-alpine",
        )
        started = True
        for _ in range(60):
            if "accepting connections" in docker(
                "exec", CONTAINER, "pg_isready", "-h", "127.0.0.1", "-U", "postgres",
                check=False,
            ):
                break
            sleep(0.5)
        else:
            raise RuntimeError("isolated PostgreSQL readiness failed")

        stage = "schema"
        psql("CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN; CREATE ROLE service_role NOLOGIN;")
        for name in ("graph-store.sql", "graph-reader.sql", "graph-runtime.sql"):
            psql((ROOT / "scripts" / "cloud" / name).read_text(encoding="utf-8"))
        psql("""
            CREATE FUNCTION nebula_graph.reject_test_receipt() RETURNS trigger
            LANGUAGE plpgsql AS $test$
            BEGIN
              IF NEW.idempotency_key = 'force-rollback' THEN
                RAISE EXCEPTION 'synthetic receipt failure';
              END IF;
              RETURN NEW;
            END
            $test$;
            CREATE TRIGGER reject_test_receipt BEFORE INSERT ON nebula_graph.runtime_receipts
            FOR EACH ROW EXECUTE FUNCTION nebula_graph.reject_test_receipt();
        """)
        seed_archive()

        stage = "connection"
        port = int(docker("port", CONTAINER, "5432/tcp").splitlines()[0].rsplit(":", 1)[1])
        connection = pg8000.dbapi.connect(
            host="127.0.0.1", port=port, user="postgres", database="postgres", timeout=5,
        )
        cursor = connection.cursor()
        cursor.execute("SET ROLE nebula_graph_writer")
        connection.commit()
        writer = PostgresAssetWriteService(cursor, OWNER)

        stage = "imported receipt and foreign owner"
        before = counts(cursor)
        receipt = writer.capture_asset(asset("asset-imported", "Imported"), idempotency_key="archive-capture")
        if not receipt.replayed:
            raise AssertionError("imported audit was not replayed")
        connection.commit()
        assert_no_append(cursor, before)
        try:
            writer.capture_asset(asset("asset-imported", "Changed"), idempotency_key="archive-capture")
            raise AssertionError("imported idempotency conflict was accepted")
        except IdempotencyConflictError:
            connection.commit()
        before = counts(cursor)
        try:
            writer.capture_asset(asset("asset-foreign", "Foreign", "another-owner"), idempotency_key="foreign-owner")
            raise AssertionError("foreign owner write was accepted")
        except GraphWriteError:
            connection.commit()
        assert_no_append(cursor, before)

        stage = "capture receipt"
        writer.capture_asset(asset("asset-runtime", "Runtime"), idempotency_key="runtime-capture")
        connection.commit()
        before = counts(cursor)
        if not writer.capture_asset(asset("asset-runtime", "Runtime"), idempotency_key="runtime-capture").replayed:
            raise AssertionError("runtime receipt was not replayed")
        connection.commit()
        assert_no_append(cursor, before)

        stage = "revision/archive/restore replays"
        revised = writer.revise_asset(
            asset_id="asset-base", name="Base v2", description="Revision",
            expected_revision=1, idempotency_key="runtime-revision",
        )
        connection.commit()
        before = counts(cursor)
        replay = writer.revise_asset(
            asset_id="asset-base", name="Base v2", description="Revision",
            expected_revision=1, idempotency_key="runtime-revision",
        )
        if not replay.replayed or replay.target_id != revised.target_id:
            raise AssertionError("revision receipt was not replayed")
        connection.commit()
        assert_no_append(cursor, before)

        archived = writer.archive_asset(revised.target_id, expected_revision=2, idempotency_key="runtime-archive")
        connection.commit()
        before = counts(cursor)
        replay = writer.archive_asset(revised.target_id, expected_revision=2, idempotency_key="runtime-archive")
        if not replay.replayed or replay.target_id != archived.target_id:
            raise AssertionError("archive receipt was not replayed")
        connection.commit()
        assert_no_append(cursor, before)

        restored = writer.restore_asset(archived.target_id, expected_revision=3, idempotency_key="runtime-restore")
        connection.commit()
        before = counts(cursor)
        replay = writer.restore_asset(archived.target_id, expected_revision=3, idempotency_key="runtime-restore")
        if not replay.replayed or replay.target_id != restored.target_id:
            raise AssertionError("restore receipt was not replayed")
        connection.commit()
        assert_no_append(cursor, before)

        stage = "same-owner CAS"
        writer.archive_asset(restored.target_id, expected_revision=4, idempotency_key="concurrent-first")
        ready, done, outcomes = Event(), Event(), []

        def competing_writer():
            other = None
            try:
                other = pg8000.dbapi.connect(
                    host="127.0.0.1", port=port, user="postgres", database="postgres", timeout=5,
                )
                other_cursor = other.cursor()
                other_cursor.execute("SET ROLE nebula_graph_writer")
                other.commit()
                ready.set()
                PostgresAssetWriteService(other_cursor, OWNER).archive_asset(
                    restored.target_id, expected_revision=4, idempotency_key="concurrent-second",
                )
                other.commit()
                outcomes.append("unexpected-success")
            except RevisionConflictError:
                if other is not None:
                    other.commit()
                outcomes.append("revision-conflict")
            except Exception:
                if other is not None:
                    other.rollback()
                outcomes.append("unexpected-error")
            finally:
                if other is not None:
                    other.close()
                done.set()

        thread = Thread(target=competing_writer, daemon=True)
        thread.start()
        if not ready.wait(5):
            raise AssertionError("second writer did not start")
        sleep(0.35)
        if done.is_set():
            raise AssertionError("owner write lock did not block the second transaction")
        connection.commit()
        if not done.wait(10):
            raise AssertionError("second writer did not finish")
        thread.join(timeout=2)
        if outcomes != ["revision-conflict"]:
            raise AssertionError("stale concurrent write was not rejected")
        connection.commit()

        stage = "partial append rollback"
        before = counts(cursor)
        try:
            writer.capture_asset(asset("asset-rollback", "Rollback"), idempotency_key="force-rollback")
            raise AssertionError("synthetic receipt failure did not fire")
        except GraphWriteError:
            connection.commit()
        assert_no_append(cursor, before)

        stage = "READ COMMITTED guard"
        connection.commit()
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        try:
            writer.capture_asset(asset("asset-repeatable-read", "Reject"), idempotency_key="reject-repeatable-read")
            raise AssertionError("REPEATABLE READ was accepted")
        except GraphWriteError as error:
            if "READ COMMITTED" not in str(error):
                raise
            connection.rollback()

        cursor.execute("SELECT count(*) FROM nebula_graph.nodes")
        archived = cursor.fetchone()[0]
        final = counts(cursor)
        if archived != 3 or final != (10, 4, 5):
            raise AssertionError("synthetic final row counts changed")
        print(
            f"isolated PostgreSQL 17 Asset writer: PASS "
            f"(runtime nodes={final[0]}, relationships={final[1]}, receipts={final[2]})"
        )
    except Exception:
        print(f"isolated PostgreSQL Asset writer: FAIL ({stage})", file=sys.stderr)
        raise SystemExit(1)
    finally:
        if connection is not None:
            connection.close()
        if started:
            docker("stop", CONTAINER, check=False)


if __name__ == "__main__":
    main()

