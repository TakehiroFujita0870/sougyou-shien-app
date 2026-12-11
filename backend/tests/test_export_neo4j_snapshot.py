from __future__ import annotations

import json
import os
from collections import Counter
from pathlib import Path
import stat
import sys

import pytest


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "scripts" / "cloud"))

import export_neo4j_snapshot as snapshot


class Entity:
    def __init__(self, element_id, properties, *, labels=(), relationship_type=None):
        self.element_id = element_id
        self.labels = set(labels)
        self.type = relationship_type
        self._properties = properties

    def items(self):
        return self._properties.items()


class Transaction:
    def __init__(self, nodes, relationships):
        self.nodes = nodes
        self.relationships = relationships
        self.queries = []
        self.committed = False

    def run(self, query):
        self.queries.append(query)
        if query == snapshot.NODE_QUERY:
            return [{"n": node} for node in self.nodes]
        if query == snapshot.RELATIONSHIP_QUERY:
            return [
                {
                    "r": relationship,
                    "start_node_element_id": start_id,
                    "end_node_element_id": end_id,
                }
                for relationship, start_id, end_id in self.relationships
            ]
        if query == snapshot.INDEX_QUERY:
            return [
                {"name": "idx_a", "create_statement": "CREATE INDEX idx_a"},
                {"name": "idx_b", "create_statement": "CREATE INDEX idx_b"},
            ]
        if query == snapshot.CONSTRAINT_QUERY:
            return [{"name": "unique_a", "create_statement": "CREATE CONSTRAINT unique_a"}]
        raise AssertionError("unexpected query")

    def commit(self):
        self.committed = True

    def rollback(self):
        self.committed = False


class Session:
    def __init__(self, transaction):
        self.transaction = transaction
        self.closed = False
        self.options = None

    def begin_transaction(self):
        return self.transaction

    def close(self):
        self.closed = True


class Driver:
    def __init__(self, nodes=None, relationships=None):
        self.transaction = Transaction(nodes or [], relationships or [])
        self.session_object = Session(self.transaction)
        self.session_calls = 0

    def session(self, **options):
        self.session_calls += 1
        self.session_object.options = options
        return self.session_object


def make_driver():
    first = Entity(
        "node:1",
        {
            "owner_id": "owner-private",
            "title": "private title body",
            "status": "deleted",
            "revision": 7,
            "search_embedding_e5base": [0.25, 0.5],
            "empty_values": [],
            "source_ref": "source:1",
        },
        labels=("Idea", "FounderGraphHistory"),
    )
    second = Entity(
        "node:2",
        {"owner_id": "owner-private", "private_note": "must stay in file only"},
        labels=("FounderGraphAudit",),
    )
    relationship = Entity(
        "rel:1",
        {"owner_id": "owner-private", "confidence": 0.875},
        relationship_type="OWNS",
    )
    return Driver(
        nodes=[first, second],
        relationships=[(relationship, "node:1", "node:2")],
    )


def test_export_is_full_sorted_private_and_verifiable(tmp_path):
    driver = make_driver()
    output = tmp_path / "snapshot"

    counts = snapshot.export_snapshot(driver, output, writers_stopped=True)

    assert counts == {"nodes": 2, "relationships": 1, "indexes": 2, "constraints": 1}
    assert driver.session_object.options == {"database": "neo4j", "default_access_mode": "READ"}
    assert driver.transaction.committed is True
    assert stat.S_IMODE(output.stat().st_mode) == 0o700
    for filename in ("manifest.json", *snapshot.DATA_FILES):
        assert stat.S_IMODE((output / filename).stat().st_mode) == 0o600
    assert snapshot.verify_snapshot(output) == counts
    manifest = json.loads((output / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["database"] == "neo4j"
    assert manifest["writers_stopped"] is True

    nodes = [json.loads(line) for line in (output / "nodes.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [node["element_id"] for node in nodes] == ["node:1", "node:2"]
    assert nodes[0]["labels"] == ["FounderGraphHistory", "Idea"]
    assert nodes[0]["properties"] == {
        "owner_id": "owner-private",
        "title": "private title body",
        "status": "deleted",
        "revision": 7,
        "search_embedding_e5base": [0.25, 0.5],
        "empty_values": [],
        "source_ref": "source:1",
    }
    relationship = json.loads((output / "relationships.jsonl").read_text(encoding="utf-8").strip())
    assert relationship["start_node_element_id"] == "node:1"
    assert relationship["end_node_element_id"] == "node:2"
    assert relationship["properties"]["confidence"] == 0.875
    assert len((output / "indexes.jsonl").read_text(encoding="utf-8").splitlines()) == 2
    assert "private title body" not in json.dumps(snapshot.verify_snapshot(output))


def test_export_requires_writer_stop_attestation_before_connecting(tmp_path):
    driver = make_driver()

    with pytest.raises(snapshot.SnapshotError, match="writers_stopped_attestation_required"):
        snapshot.export_snapshot(driver, tmp_path / "snapshot", writers_stopped=False)

    assert driver.session_calls == 0
    assert not (tmp_path / "snapshot").exists()


def test_cli_requires_writer_stop_attestation_before_connecting(tmp_path, monkeypatch, capsys):
    def fail_if_connected():
        raise AssertionError("database connection must not be attempted")

    monkeypatch.setattr(snapshot, "_connect_driver", fail_if_connected)

    assert snapshot.main(["export", "--output-dir", str(tmp_path / "snapshot")]) == 1
    assert capsys.readouterr().err == "snapshot_failed:writers_stopped_attestation_required\n"
    assert not (tmp_path / "snapshot").exists()


def test_export_cleanup_closes_snapshot_directory_once(tmp_path, monkeypatch):
    output = tmp_path / "snapshot"
    driver = Driver(nodes=[Entity("node:1", {"unsupported": {"nested": "map"}}, labels=("Idea",))])
    opened = snapshot._open_private_output_dir(output)
    monkeypatch.setattr(snapshot, "_open_private_output_dir", lambda _: opened)
    real_close = os.close
    close_counts = Counter()

    def track_close(descriptor):
        close_counts[descriptor] += 1
        real_close(descriptor)

    monkeypatch.setattr(snapshot.os, "close", track_close)
    with pytest.raises(snapshot.SnapshotError, match="unsupported_property_type"):
        snapshot.export_snapshot(driver, output, writers_stopped=True)

    assert close_counts[opened[1]] == 1
    assert not output.exists()


def test_export_never_overwrites_an_existing_snapshot(tmp_path):
    driver = make_driver()
    output = tmp_path / "snapshot"
    snapshot.export_snapshot(driver, output, writers_stopped=True)
    original = (output / "manifest.json").read_bytes()

    with pytest.raises(snapshot.SnapshotError, match="output_path_exists"):
        snapshot.export_snapshot(driver, output, writers_stopped=True)

    assert (output / "manifest.json").read_bytes() == original


@pytest.mark.parametrize(
    "value",
    [
        {"nested": "map"},
        True,
        [1, 2],
        [0.1, float("inf")],
        float("nan"),
    ],
)
def test_export_rejects_unsupported_property_values(value):
    with pytest.raises(snapshot.SnapshotError):
        snapshot._property_value(value)


def test_verifier_detects_tampering(tmp_path):
    output = tmp_path / "snapshot"
    snapshot.export_snapshot(make_driver(), output, writers_stopped=True)
    with (output / "nodes.jsonl").open("ab") as stream:
        stream.write(b" ")

    with pytest.raises(snapshot.SnapshotError, match="snapshot_hash_mismatch"):
        snapshot.verify_snapshot(output)


def test_verifier_accepts_legacy_v1_manifest(tmp_path):
    output = tmp_path / "snapshot"
    snapshot.export_snapshot(make_driver(), output, writers_stopped=True)
    manifest_path = output / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("database")
    manifest.pop("writers_stopped")
    manifest_path.write_bytes(snapshot._canonical_json(manifest) + b"\n")

    assert snapshot.verify_snapshot(output) == {
        "nodes": 2,
        "relationships": 1,
        "indexes": 2,
        "constraints": 1,
    }


def test_inventory_prints_aggregate_counts_only(monkeypatch, capsys):
    driver = make_driver()
    monkeypatch.setattr(snapshot, "_connect_driver", lambda: (driver, lambda _: None))

    assert snapshot.main(["inventory"]) == 0

    output = capsys.readouterr().out
    assert "private title body" not in output
    assert "must stay in file only" not in output
    result = json.loads(output)
    assert result["counts"]["nodes"] == 2
    assert result["counts"]["relationships"] == 1
    assert result["node_label_counts"]["FounderGraphHistory"] == 1
    assert result["property_value_type_counts"]["list<float>"] == 1
    assert all(query.startswith(("MATCH", "SHOW")) for query in driver.transaction.queries)


def test_export_rejects_symlinked_parent_and_onedrive(tmp_path, monkeypatch):
    real_parent = tmp_path / "private-parent"
    real_parent.mkdir()
    link_parent = tmp_path / "linked-parent"
    link_parent.symlink_to(real_parent, target_is_directory=True)
    with pytest.raises(snapshot.SnapshotError, match="symlink_path"):
        snapshot.export_snapshot(make_driver(), link_parent / "snapshot", writers_stopped=True)

    onedrive = tmp_path / "OneDrive"
    onedrive.mkdir()
    monkeypatch.setenv("OneDrive", str(onedrive))
    with pytest.raises(snapshot.SnapshotError, match="output_inside_onedrive"):
        snapshot.export_snapshot(make_driver(), onedrive / "snapshot", writers_stopped=True)
