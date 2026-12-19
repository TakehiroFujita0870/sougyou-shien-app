"""Replay a synthetic v1 backup through migration, v2 export and v2 restore.

Call check(connect) with a fresh, disposable PostgreSQL 17 database only.
"""
import importlib.util
from io import BytesIO
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "backend"))
from nebula import founder_graph_postgres_backup as v1
from nebula import founder_graph_postgres_relational_backup as v2


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def check(connect):
    legacy_restore = module("legacy_restore", "scripts/cloud/restore-postgres-backup.py")
    restore = module("relational_restore", "scripts/cloud/restore-relational.py")
    oversized = BytesIO(b"x" * (restore.MAX_FRAME_BYTES * 2))
    try:
        restore.read_frames(restore.bounded_frames(oversized))
        raise AssertionError("accepted an unterminated oversized frame")
    except restore.RestoreError:
        assert oversized.tell() == restore.MAX_FRAME_BYTES + 1
    db = connect()
    cur = db.cursor()

    def fetch(sql, params):
        values = []

        def bind(match):
            values.append(params[match.group(1)])
            return "%s::text" if match.group(1) == "owner_id" else "%s"

        cur.execute(re.sub(r"%\((\w+)\)s", bind, sql), tuple(values))
        return [{"frame_order": row[0], "frame": row[1]} for row in cur.fetchall()]

    try:
        cur.execute("create role anon; create role authenticated; create role service_role bypassrls")
        for name in ("graph-store.sql", "graph-reader.sql", "graph-runtime.sql", "graph-aggregate.sql",
                     "graph-backup-reader.sql"):
            cur.execute((ROOT / "scripts/cloud" / name).read_text(encoding="utf-8"))

        owner = "owner-mvp"
        body = {"owner_id": owner, "id": "synthetic-idea", "revision": 0, "title": "合成",
                "status": "draft", "egress_policy": "local_only",
                "created_at": "2030-01-01T00:00:00.020000+09:00"}
        idea = {"record_type": "node", "element_id": "synthetic-element", "labels": ["Idea"],
                "properties": {"owner_id": owner, "id": body["id"], "node_type": "idea",
                               "revision": 0, "status": "draft", "egress_policy": "local_only",
                               "payload_json": json.dumps(body, ensure_ascii=False)}}
        cleanup = {"record_type": "node", "element_id": "synthetic-cleanup-element",
                   "labels": ["FounderGraphCleanupAudit"], "properties": {
                       "id": "synthetic-cleanup", "owner_id": owner, "key": "synthetic-cleanup-key",
                       "fingerprint": "a" * 64, "journal_sequence": 1, "result": '{"ok":true}'}}
        cur.execute("insert into import_chunks values ('nodes-0','nodes',%s,100,1,true)", ("b" * 64,))
        cur.execute("insert into nodes(element_id,import_chunk_id,raw_line) values (%s,'nodes-0',%s)",
                    (idea["element_id"], json.dumps(idea, ensure_ascii=False)))
        cur.execute("insert into runtime_nodes(element_id,record) values (%s,%s::jsonb)",
                    (cleanup["element_id"], json.dumps(cleanup)))
        cur.execute("insert into runtime_receipts(owner_id,idempotency_key,operation,fingerprint,receipt) "
                    "values (%s,'synthetic-once','test',%s,'{}')", (owner, "c" * 64))
        original = v1.export_snapshot(fetch, owner_id=owner)
        cur.execute("truncate aggregate_snapshots,runtime_relationships,relationships,schema_definitions,"
                    "runtime_nodes,nodes,import_chunks,runtime_receipts")
        cur.execute("begin")
        legacy_restore.restore_snapshot(cur, original.splitlines(keepends=True))
        cur.execute("commit")
        schemas = ROOT / "scripts/cloud/relational"
        for path in sorted(schemas.glob("[0-9]*.sql")):
            cur.execute(path.read_text(encoding="utf-8"))
        for script in ("01-reader", "04-backup"):
            cur.execute((schemas / "activation" / f"{script}.sql").read_text(encoding="utf-8"))
        cur.execute("begin isolation level repeatable read")
        cur.execute("select migrate_v1()")
        assert cur.fetchone()[0] > 0
        cur.execute("set local role nebula_graph_reader")
        snapshot = v2.export_snapshot(fetch, owner_id=owner)
        assert json.loads(snapshot.splitlines()[-1])["table_counts"]["runtime_receipts"] == 1
        cur.execute("rollback")
        # This legacy table is shared with v2. The remaining v2 tables rolled back.
        cur.execute("delete from runtime_receipts")
        cur.execute("begin")
        damaged = snapshot.splitlines(keepends=True)
        damaged[-1] = damaged[-1].replace(b'"record_count":', b'"wrong_count":', 1)
        try:
            restore.restore_snapshot(cur, damaged)
        except restore.RestoreError:
            pass
        else:
            raise AssertionError("corrupt backup accepted")
        cur.execute("select count(*) from record_versions")
        assert cur.fetchone()[0] == 0
        restore.restore_snapshot(cur, restore.bounded_frames(BytesIO(snapshot)))
        cur.execute("commit")
        cur.execute("select result from cleanup_receipts where owner_id=%s and id='synthetic-cleanup'", (owner,))
        assert cur.fetchone()[0] == '{"ok":true}'
        cur.execute("begin isolation level repeatable read read only")
        cur.execute("set local role nebula_graph_reader")
        restored = v2.export_snapshot(fetch, owner_id=owner)
        cur.execute("commit")
        assert restored.splitlines()[1:] == snapshot.splitlines()[1:]
    finally:
        db.close()

    # A subprocess running Docker must never consume the backup on the parent's
    # standard input. Exercise the real command too, including WSL interop.
    subprocess.run(
        [sys.executable, str(ROOT / "scripts/cloud/restore-relational.py"), "--stdin"],
        input=snapshot, capture_output=True, check=True, timeout=120,
    )
