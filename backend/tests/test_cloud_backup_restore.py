"""Offline recovery ingress must fail before touching a target database."""
import importlib.util
import json
from hashlib import sha256
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "nebula_offline_restore", Path(__file__).resolve().parents[2] / "scripts/cloud/restore-postgres-backup.py",
)
restore = importlib.util.module_from_spec(spec)
spec.loader.exec_module(restore)


def snapshot(*, owner="owner-mvp", table="nodes", hash_override=None):
    raw = json.dumps({"element_id": "synthetic-source", "record_type": "node", "labels": ["Source"],
        "properties": {"id": "synthetic-source", "owner_id": owner, "title": "合成資料"}}, ensure_ascii=False)
    line = json.dumps({"type": "record", "table": table, "record": {
        "element_id": "synthetic-source", "import_chunk_id": "nodes-1", "raw_line": raw}}, ensure_ascii=False).encode() + b"\n"
    return [
        json.dumps({"type": "header", "format": "nebula-backup-v1", "owner_id": "owner-mvp",
            "snapshot_started_at": "2026-12-11T00:00:00Z"}).encode() + b"\n",
        line,
        json.dumps({"type": "trailer", "record_count": 1, "table_counts": {table: 1},
            "records_sha256": hash_override or sha256(line).hexdigest()}).encode() + b"\n",
    ], raw


def test_offline_validation_preserves_the_original_unicode_raw_line():
    frames, original = snapshot()
    records, count = restore._validated(frames)
    assert count == 1
    assert records["nodes"][0]["raw_line"] == original


@pytest.mark.parametrize("arguments", [
    {"owner": "another-owner"}, {"table": "public.learning_records"},
    {"hash_override": "0" * 64},
])
def test_foreign_records_unknown_tables_and_bad_hashes_never_reach_sql(arguments):
    class NoDatabaseAccess:
        def execute(self, *_):
            pytest.fail("invalid input reached the database")
    frames, _ = snapshot(**arguments)
    with pytest.raises(restore.RestoreError):
        restore.restore_snapshot(NoDatabaseAccess(), frames)


def test_incomplete_stream_never_reaches_sql():
    frames, _ = snapshot()
    with pytest.raises(restore.RestoreError):
        restore.restore_snapshot(None, frames[:-1])
