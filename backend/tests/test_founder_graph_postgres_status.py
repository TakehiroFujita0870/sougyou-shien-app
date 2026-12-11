import pytest

from nebula.founder_graph_postgres_status import JOB_COUNTS_SQL, OVERVIEW_SQL, PostgresStatusStore
from nebula.local_graph_processing import GraphProcessingReadError
from nebula.local_overview import read_local_overview


def test_overview_reuses_the_existing_owner_and_payload_validation():
    calls = []

    def fetch(sql, params):
        calls.append((sql, params))
        return [{"id": "foreign", "owner_id": "other", "node_type": "asset", "status": "active", "revision": 1,
                 "payload_json": '{}'}]

    result = read_local_overview(PostgresStatusStore(fetch), owner_id="owner-mvp")
    assert result.status == "failed"
    assert calls == [(OVERVIEW_SQL, {"owner_id": "owner-mvp", "node_types": ["idea", "person", "asset", "report_version"]})]


def test_job_counts_come_only_from_persisted_rows_and_are_owner_bound():
    calls = []

    def fetch(sql, params):
        calls.append((sql, params))
        return [{"state": "pending", "count": 2}, {"state": "failed", "count": 1}]

    assert PostgresStatusStore(fetch).read_counts("owner-mvp") == {
        "pending": 2, "leased": 0, "succeeded": 0, "failed": 1, "superseded": 0,
    }
    assert calls == [(JOB_COUNTS_SQL, {"owner_id": "owner-mvp"})]


@pytest.mark.parametrize("rows", [
    [{"state": "unknown", "count": 1}], [{"state": "pending", "count": -1}],
    [{"state": "pending", "count": True}], [{"state": "pending", "count": "1"}],
    [{"state": "pending", "count": 1}, {"state": "pending", "count": 1}],
])
def test_corrupt_jobs_never_turn_into_zero_or_success(rows):
    with pytest.raises(GraphProcessingReadError):
        PostgresStatusStore(lambda *_: rows).read_counts("owner-mvp")


def test_empty_owner_is_rejected_before_database_access():
    def reject(*_):
        raise AssertionError("database must not be called")

    for method in ("read_counts", "read_overview"):
        with pytest.raises(ValueError):
            getattr(PostgresStatusStore(reject), method)("")
