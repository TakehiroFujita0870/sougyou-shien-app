from types import SimpleNamespace
import json

import pytest

from nebula.founder_graph import Source
from nebula.founder_graph_postgres_admin_write import PostgresGraphAdminWritePort, _JOURNAL
from nebula.founder_graph_postgres_asset_write import _INSERT_NODE
from nebula.founder_graph_write import GraphWriteError


OWNER = "owner-mvp"


class JournalDatabase:
    """The rows outlive each adapter, like separate owner requests."""
    def __init__(self):
        self.records = []
        self.rows = []

    def execute(self, sql, params=None):
        if sql.startswith("SELECT pg_advisory_xact_lock"):
            self.rows = []
        elif sql == "SELECT current_setting('transaction_isolation')":
            self.rows = [("read committed",)]
        elif sql == _JOURNAL:
            owner, key = params
            records = sorted((record for record in self.records
                if record["properties"]["owner_id"] == owner and record["properties"]["key"] == key),
                key=lambda record: record["properties"].get("journal_sequence", 0), reverse=True)
            self.rows = [(json.dumps(record),) for record in records[:2]]
        elif sql == _INSERT_NODE:
            record = json.loads(params[1])
            assert record["element_id"] == params[0]
            self.records.append(record)
            self.rows = []
        else:
            raise AssertionError("unexpected journal SQL")

    def fetchall(self):
        return self.rows


def writer(database):
    port = PostgresGraphAdminWritePort(database, owner_id=OWNER, reader=SimpleNamespace(
        owner_id=OWNER, transaction_cursor=database, invalidate=lambda: None,
    ))
    port.workspace = SimpleNamespace(ensure_write_transaction=lambda: None)
    return port


def test_journal_survives_new_adapter_and_retains_append_only_step_history():
    database = JournalDatabase()
    first = writer(database)
    assert first.write_cleanup_journal("cleanup-a", "a" * 64, {"state": "started"}) is None
    second = writer(database)
    assert second.write_cleanup_journal("cleanup-a", "a" * 64) == {"state": "started"}
    assert second.write_cleanup_journal("cleanup-a", "a" * 64, {"state": "complete"}) == {"state": "started"}
    assert writer(database).write_cleanup_journal("cleanup-a", "a" * 64) == {"state": "complete"}
    assert [record["properties"]["journal_sequence"] for record in database.records] == [1, 2]
    assert len({record["element_id"] for record in database.records}) == 2
    assert all(record["labels"] == ["FounderGraphCleanupAudit"] for record in database.records)


def test_changed_cleanup_request_cannot_reuse_a_completed_journal_key():
    database = JournalDatabase()
    writer(database).write_cleanup_journal("cleanup-a", "a" * 64, {"state": "complete"})
    with pytest.raises(GraphWriteError, match="conflict"):
        writer(database).write_cleanup_journal("cleanup-a", "b" * 64, {"state": "started"})
    assert len(database.records) == 1


def test_original_imported_journal_is_read_without_rewriting_it():
    database = JournalDatabase()
    database.records.append({"properties": {
        "owner_id": OWNER, "key": "old-key", "fingerprint": "c" * 64,
        "result": json.dumps({"state": "complete"}),
    }})
    assert writer(database).write_cleanup_journal("old-key", "c" * 64) == {"state": "complete"}
    assert len(database.records) == 1


def test_foreign_owner_and_oversized_results_do_not_append():
    database = JournalDatabase()
    database.records.append({"properties": {
        "owner_id": "another-owner", "key": "same-key", "fingerprint": "b" * 64,
        "journal_sequence": 1, "result": {"state": "complete"},
    }})
    assert writer(database).write_cleanup_journal("same-key", "a" * 64) is None
    with pytest.raises(GraphWriteError, match="bound"):
        writer(database).write_cleanup_journal("same-key", "a" * 64, {"text": "x" * (256 * 1024)})
    assert len(database.records) == 1


def test_admin_mutation_port_rejects_foreign_source_and_general_put_node():
    port = writer(JournalDatabase())
    source = Source(owner_id="another-owner", title="Synthetic", locator="https://example.invalid")
    for operation in ("archive_synthetic", "put_node"):
        with pytest.raises(GraphWriteError, match="unsupported"):
            port.put_node(source, expected_revision=1, idempotency_key="x", operation=operation, actor="owner")


def test_admin_writer_rejects_a_reader_from_another_transaction():
    database = JournalDatabase()
    with pytest.raises(ValueError, match="same transaction"):
        PostgresGraphAdminWritePort(database, owner_id=OWNER, reader=SimpleNamespace(
            owner_id=OWNER, transaction_cursor=JournalDatabase(), invalidate=lambda: None,
        ))
