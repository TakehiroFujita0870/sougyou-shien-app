from __future__ import annotations

import copy
from hashlib import sha256
import json

import pytest

from nebula.founder_graph import Asset, EgressPolicy, Idea, Status
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_asset_write import PostgresAssetWriteService
from nebula.founder_graph_write import GraphWriteError, IdempotencyConflictError, RevisionConflictError


OWNER = "owner-fixture"


def asset(identity="asset-root", *, name="Root", owner=OWNER, status=Status.ACTIVE,
          revision=1, supersedes_id=None):
    return Asset(
        owner_id=owner, id=identity, name=name, status=status, revision=revision,
        supersedes_id=supersedes_id, egress_policy=EgressPolicy.SHAREABLE,
    )


def node_record(value, element_id=None):
    return {
        "element_id": element_id or f"archive:{value.id}",
        "record_type": "node",
        "labels": ["Asset"],
        "properties": node_properties(value),
    }


class FakeCursor:
    """Small DB-API cursor fixture for the caller-owned transaction contract."""

    def __init__(self, records=(), relationships=()):
        self.records = list(copy.deepcopy(records))
        self.relationship_records = list(copy.deepcopy(relationships))
        self.runtime_nodes = []
        self.runtime_relationships = []
        self.runtime_receipts = []
        self.calls = []
        self._rows = []
        self._savepoints = {}
        self.fail_receipt_insert = False
        self.commits = 0
        self.isolation = "read committed"

    def execute(self, sql, params=()):
        normalized = " ".join(sql.lower().split())
        values = tuple(params)
        self.calls.append((sql, values))
        self._rows = []
        if normalized == "select current_setting('transaction_isolation')":
            self._rows = [(self.isolation,)]
        elif normalized.startswith("savepoint "):
            self._savepoints[normalized.split()[-1]] = copy.deepcopy((
                self.runtime_nodes, self.runtime_relationships, self.runtime_receipts,
            ))
        elif normalized.startswith("rollback to savepoint "):
            savepoint = normalized.split()[-1]
            self.runtime_nodes, self.runtime_relationships, self.runtime_receipts = copy.deepcopy(
                self._savepoints[savepoint]
            )
        elif normalized.startswith("release savepoint "):
            self._savepoints.pop(normalized.split()[-1], None)
        elif "from nebula_graph.runtime_receipts" in normalized:
            owner_id, key = values
            self._rows = [
                (row["operation"], row["fingerprint"], json.dumps(row["receipt"]))
                for row in self.runtime_receipts
                if row["owner_id"] == owner_id and row["idempotency_key"] == key
            ]
        elif "from nebula_graph.read_nodes" in normalized:
            view = self.records + [
                {"element_id": row["element_id"], "record_type": "node", **row["record"]}
                for row in self.runtime_nodes
            ]
            if "any(%s::text[])" in normalized:
                if len(values) == 1:
                    wanted = set(values[0])
                    self._rows = [(row["element_id"],) for row in view if row.get("element_id") in wanted]
                else:
                    owner_id, wanted = values[0], set(values[1])
                    self._rows = [
                        (row["element_id"], json.dumps(row)) for row in view
                        if row.get("properties", {}).get("owner_id") == owner_id
                        and row.get("properties", {}).get("id") in wanted
                    ]
            elif "node_type'='asset'" in normalized:
                owner_id = values[0]
                self._rows = [
                    (row["element_id"], json.dumps(row)) for row in view
                    if row.get("properties", {}).get("owner_id") == owner_id
                    and row.get("properties", {}).get("node_type") == "asset"
                ]
            elif "foundergraphaudit" in normalized:
                owner_id = values[0]
                key = values[1]
                self._rows = [
                    (row["element_id"], json.dumps(row)) for row in view
                    if row.get("properties", {}).get("owner_id") == owner_id
                    and "FounderGraphAudit" in row.get("labels", ())
                    and row.get("properties", {}).get("idempotency_key") == key
                ]
            else:
                key = values[1]
                self._rows = [
                    (row["element_id"], json.dumps(row)) for row in view
                    if row.get("properties", {}).get("owner_id") == owner_id
                    and (
                        row.get("properties", {}).get("node_type") == "asset"
                        or "FounderGraphAudit" in row.get("labels", ())
                        and row.get("properties", {}).get("idempotency_key") == key
                    )
                ]
        elif "from nebula_graph.read_relationships" in normalized:
            ids, owner_id, logical_ids = set(values[0]), values[1], set(values[2])
            view = self.relationship_records + [
                {"element_id": row["element_id"], "record": row["record"]} for row in self.runtime_relationships
            ]
            self._rows = [
                (row["element_id"],) for row in view
                if row.get("element_id") in ids
                or row.get("record", {}).get("properties", {}).get("owner_id") == owner_id
                and row.get("record", {}).get("properties", {}).get("id") in logical_ids
            ]
        elif normalized.startswith("insert into nebula_graph.runtime_nodes"):
            element_id, raw_record = values
            record = json.loads(raw_record)
            self.runtime_nodes.append({"element_id": element_id, "record": record})
        elif normalized.startswith("insert into nebula_graph.runtime_relationships"):
            element_id, raw_record = values
            self.runtime_relationships.append({"element_id": element_id, "record": json.loads(raw_record)})
        elif normalized.startswith("insert into nebula_graph.runtime_receipts"):
            if self.fail_receipt_insert:
                raise RuntimeError("synthetic insert failure")
            owner_id, key, operation, fingerprint, raw_receipt = values
            self.runtime_receipts.append({
                "owner_id": owner_id, "idempotency_key": key, "operation": operation,
                "fingerprint": fingerprint, "receipt": json.loads(raw_receipt),
            })
        return self

    def fetchall(self):
        return list(self._rows)

    def commit(self):
        self.commits += 1


def test_capture_asset_appends_record_and_receipt_without_committing_caller_tx():
    cursor = FakeCursor()
    store = PostgresAssetWriteService(cursor, OWNER)
    value = asset("asset-new", name="New")

    receipt = store.put_node(value, idempotency_key="capture-1", operation="capture_asset")

    assert (receipt.operation, receipt.target_id, receipt.target_type, receipt.revision) == (
        "capture_asset", "asset-new", "asset", 1,
    )
    assert len(cursor.runtime_nodes) == 2
    saved = next(row["record"] for row in cursor.runtime_nodes if "Asset" in row["record"]["labels"])
    assert saved["properties"] == node_properties(value)
    assert len(cursor.runtime_receipts) == 1
    assert cursor.runtime_receipts[0]["receipt"]["idempotency_key"] == "capture-1"
    assert cursor.commits == 0
    assert not any("update " in sql.lower() or "delete " in sql.lower() for sql, _ in cursor.calls)
    assert "pg_advisory_xact_lock" in cursor.calls[0][0]
    assert cursor.calls[0][1] == ("nebula-write:" + OWNER,)
    assert cursor.calls[1][0] == "SELECT current_setting('transaction_isolation')"


def test_edit_archive_restore_append_history_and_supersedes_edges():
    root = asset()
    original = node_record(root)
    cursor = FakeCursor([original])
    store = PostgresAssetWriteService(cursor, OWNER)

    revised = store.revise_asset(
        asset_id=root.id, name="Revised", description="Updated", expected_revision=1,
        idempotency_key="edit-1",
    )
    archived = store.archive_asset(revised.target_id, expected_revision=2, idempotency_key="archive-1")
    restored = store.restore_asset(archived.target_id, expected_revision=3, idempotency_key="restore-1")

    assert (revised.revision, archived.revision, restored.revision) == (2, 3, 4)
    assert len(cursor.runtime_nodes) == 6
    assert len(cursor.runtime_relationships) == 3
    first_edge = cursor.runtime_relationships[0]["record"]
    assert first_edge["type"] == "SUPERSEDES"
    assert first_edge["properties"]["owner_id"] == OWNER
    assert first_edge["start_node_element_id"].startswith("runtime-node:")
    assert first_edge["end_node_element_id"] == original["element_id"]
    assert cursor.records == [original]

    with pytest.raises(RevisionConflictError):
        store.archive_asset(restored.target_id, expected_revision=3, idempotency_key="stale-archive")


@pytest.mark.parametrize("scalar_revision", [0, 1])
def test_legacy_initial_asset_without_lineage_fields_can_be_edited(scalar_revision):
    root = asset()
    record = node_record(root)
    props = record["properties"]
    payload = json.loads(props["payload_json"])
    for key in ("revision", "supersedes_id"):
        payload.pop(key)
    props["payload_json"] = json.dumps(payload)
    props["revision"] = scalar_revision
    props.pop("supersedes_id", None)
    original = copy.deepcopy(record)
    cursor = FakeCursor([record])
    result = PostgresAssetWriteService(cursor, OWNER).revise_asset(
        asset_id=root.id, name="Revised", description="Updated", expected_revision=1,
        idempotency_key="legacy-edit",
    )
    assert result.revision == 2
    assert cursor.records == [original]
    assert len(cursor.runtime_nodes) == 2
    assert cursor.runtime_relationships[0]["record"]["end_node_element_id"] == record["element_id"]


def test_runtime_and_imported_audit_receipts_replay_or_reject_key_reuse():
    cursor = FakeCursor()
    store = PostgresAssetWriteService(cursor, OWNER)
    value = asset("asset-new", name="First")

    initial = store.put_node(value, idempotency_key="capture-1", operation="capture_asset")
    runtime_node_count = len(cursor.runtime_nodes)
    replay = store.put_node(value, idempotency_key="capture-1", operation="capture_asset")

    assert replay == initial.__class__(
        initial.operation, initial.target_id, initial.target_type, initial.revision,
        initial.idempotency_key, replayed=True,
    )
    assert len(cursor.runtime_nodes) == runtime_node_count

    cursor.runtime_receipts.clear()
    imported_replay = store.put_node(value, idempotency_key="capture-1", operation="capture_asset")
    assert imported_replay.replayed is True
    assert len(cursor.runtime_nodes) == runtime_node_count

    with pytest.raises(IdempotencyConflictError):
        store.put_node(asset("asset-new", name="Different"), idempotency_key="capture-1", operation="capture_asset")


def test_asset_workspace_rejects_branch_and_non_asset_write():
    root = asset()
    left = asset("asset-left", name="Left", revision=2, supersedes_id=root.id)
    right = asset("asset-right", name="Right", revision=2, supersedes_id=root.id)
    cursor = FakeCursor([node_record(root), node_record(left), node_record(right)])
    store = PostgresAssetWriteService(cursor, OWNER)

    with pytest.raises(GraphWriteError):
        store.archive_asset(root.id, expected_revision=1, idempotency_key="archive-branch")
    with pytest.raises(GraphWriteError):
        store.put_node(Idea(owner_id=OWNER, title="Other type"), idempotency_key="wrong-type", operation="capture_asset")
    assert not cursor.runtime_nodes and not cursor.runtime_relationships and not cursor.runtime_receipts


def test_writer_checks_archive_element_id_collisions_through_union_view():
    value = asset("asset-new")
    colliding_element_id = "runtime-node:" + sha256(f"{OWNER}\0{value.id}".encode()).hexdigest()
    other = Idea(owner_id=OWNER, title="Other node", id="idea-other")
    collision = {
        "element_id": colliding_element_id, "record_type": "node", "labels": ["Idea"],
        "properties": node_properties(other),
    }
    cursor = FakeCursor([collision])

    with pytest.raises(GraphWriteError):
        PostgresAssetWriteService(cursor, OWNER).put_node(
            value, idempotency_key="capture-collision", operation="capture_asset",
        )

    assert cursor.runtime_nodes == []
    assert cursor.runtime_receipts == []
    assert any("nebula_graph.read_nodes" in sql and "element_id=ANY" in sql for sql, _ in cursor.calls)
    assert any("record->'properties'->>'id'=ANY" in sql for sql, _ in cursor.calls)

    identity_collision = {
        "element_id": "archive:idea-other", "record_type": "node", "labels": ["Idea"],
        "properties": node_properties(Idea(owner_id=OWNER, title="Same logical id", id=value.id)),
    }
    cursor = FakeCursor([identity_collision])
    with pytest.raises(GraphWriteError):
        PostgresAssetWriteService(cursor, OWNER).put_node(
            value, idempotency_key="capture-logical-collision", operation="capture_asset",
        )
    assert cursor.runtime_nodes == []
    assert any("record->'properties'->>'id'=ANY" in sql for sql, _ in cursor.calls)


def test_failed_append_rolls_back_to_caller_savepoint():
    cursor = FakeCursor()
    cursor.fail_receipt_insert = True
    store = PostgresAssetWriteService(cursor, OWNER)

    with pytest.raises(GraphWriteError):
        store.put_node(asset("asset-new"), idempotency_key="capture-fail", operation="capture_asset")

    assert cursor.runtime_nodes == []
    assert cursor.runtime_relationships == []
    assert cursor.runtime_receipts == []
    assert cursor.commits == 0


def test_writer_rejects_snapshot_isolation_before_record_reads():
    cursor = FakeCursor()
    cursor.isolation = "repeatable read"

    with pytest.raises(GraphWriteError, match="READ COMMITTED"):
        PostgresAssetWriteService(cursor, OWNER).capture_asset(
            asset("asset-new"), idempotency_key="capture-snapshot",
        )

    assert "pg_advisory_xact_lock" in cursor.calls[0][0]
    assert cursor.calls[1][0] == "SELECT current_setting('transaction_isolation')"
    assert len(cursor.calls) == 2
    assert cursor.runtime_nodes == []
    assert cursor.runtime_relationships == []
    assert cursor.runtime_receipts == []
