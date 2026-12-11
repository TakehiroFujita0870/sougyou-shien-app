import pytest

from nebula.founder_graph_postgres_backup import (
    BackupExportError, MAX_EXPORT_BYTES, MAX_FRAME_BYTES, export_snapshot,
)


def rows():
    return [
        {"frame_order": 0, "frame": '{"type":"header"}'},
        {"frame_order": 1, "frame": '{"type":"record","note":"合成資料"}'},
        {"frame_order": 2, "frame": '{"type":"trailer"}'},
    ]


def test_export_preserves_exact_sql_frames_without_parsing_private_records():
    supplied = rows()
    calls = []
    def fetch(sql, params):
        calls.append((sql, params))
        return supplied
    result = export_snapshot(fetch, owner_id="owner-mvp")
    assert result == ("\n".join(row["frame"] for row in supplied) + "\n").encode()
    assert len(calls) == 1
    assert calls[0][1]["owner_id"] == "owner-mvp"
    assert "MATERIALIZED" in calls[0][0]


@pytest.mark.parametrize("change", [
    lambda value: value.pop(),
    lambda value: value[1].update(frame_order=True),
    lambda value: value[1].update(frame="unexpected\nframe"),
    lambda value: value[1].update(frame="x" * (MAX_FRAME_BYTES + 1)),
    lambda value: value[1].update(frame=None),
])
def test_incomplete_or_unbounded_frames_fail_without_returning_a_partial_export(change):
    supplied = rows()
    change(supplied)
    with pytest.raises(BackupExportError, match="backup export is unavailable"):
        export_snapshot(lambda *_: supplied, owner_id="owner-mvp")


def test_total_size_owner_and_database_failures_are_bounded_and_sanitized():
    supplied = [rows()[0]] + [{"frame_order": 1, "frame": "x" * MAX_FRAME_BYTES}] * (MAX_EXPORT_BYTES // MAX_FRAME_BYTES + 1) + [rows()[-1]]
    with pytest.raises(BackupExportError):
        export_snapshot(lambda *_: supplied, owner_id="owner-mvp")
    def unavailable(*_):
        raise RuntimeError("private database diagnostic")
    with pytest.raises(BackupExportError) as error:
        export_snapshot(unavailable, owner_id="owner-mvp")
    assert "private" not in str(error.value)
    with pytest.raises(BackupExportError):
        export_snapshot(lambda *_: pytest.fail("owner must be checked before reading"), owner_id="another-owner")
