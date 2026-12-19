import hashlib
import json

import pytest

from nebula.founder_graph_postgres_backup import BackupExportError, MAX_FRAME_BYTES
from nebula.founder_graph_postgres_relational_backup import EXPORT_SQL, TABLE_KEYS, export_snapshot


def frame(order, obj):
    return {"frame_order": order, "frame": json.dumps(obj, ensure_ascii=False, separators=(",", ":"))}


def test_v2_export_hashes_exact_lines_and_all_tables():
    rows = [frame(0, {"type": "header", "format": "nebula-backup-v2", "owner_id": "owner-mvp"}),
            frame(1, {"type": "record", "table": "ideas", "record": {"owner_id": "owner-mvp", "id": "合成"}}),
            frame(1, {"type": "record", "table": "claims", "record": {"owner_id": "owner-mvp", "id": "c"}}),
            frame(1, {"type": "record", "table": "ideas", "record": {"owner_id": "owner-mvp", "id": "b"}})]
    calls = []
    def fetch(sql, params):
        calls.append((sql, params))
        return rows
    lines = export_snapshot(fetch, owner_id="owner-mvp").splitlines(keepends=True)
    trailer = json.loads(lines[-1])
    digest = lambda data: hashlib.sha256(data).hexdigest()
    assert lines[:-1] == [(row["frame"] + "\n").encode() for row in rows]
    assert trailer["records_sha256"] == digest(b"".join(lines[1:-1]))
    assert trailer["table_counts"] == {k: 2 if k == "ideas" else 1 if k == "claims" else 0 for k in TABLE_KEYS}
    assert trailer["table_sha256"]["ideas"] == digest(lines[1] + lines[3])
    assert trailer["table_sha256"]["write_journal"] == digest(b"")
    assert len(calls) == 1 and calls[0][1]["owner_id"] == "owner-mvp"
    assert all(f'nebula_graph."{table}"' in EXPORT_SQL for table in TABLE_KEYS)
    assert "MATERIALIZED" in EXPORT_SQL


@pytest.mark.parametrize("bad", [
    {"type": "record", "table": "ideas", "record": {"owner_id": "other"}},
    {"type": "record", "table": "unknown", "record": {"owner_id": "owner-mvp"}},
    {"type": "record", "table": "ideas", "record": None},
    {"type": "trailer"},
])
def test_rejects_invalid_or_foreign_records(bad):
    rows = [frame(0, {"type": "header", "format": "nebula-backup-v2", "owner_id": "owner-mvp"}), frame(1, bad)]
    with pytest.raises(BackupExportError, match="backup export is unavailable"):
        export_snapshot(lambda *_: rows, owner_id="owner-mvp")


def test_owner_limits_and_errors_are_sanitized():
    with pytest.raises(BackupExportError):
        export_snapshot(lambda *_: pytest.fail("must not read"), owner_id="other")
    with pytest.raises(BackupExportError) as error:
        export_snapshot(lambda *_: [{"frame_order": 0, "frame": "x" * (MAX_FRAME_BYTES + 1)}], owner_id="owner-mvp")
    assert str(error.value) == "backup export is unavailable"
    def failed(*_):
        raise RuntimeError("private diagnostic")
    with pytest.raises(BackupExportError) as error:
        export_snapshot(failed, owner_id="owner-mvp")
    assert "private" not in str(error.value)
