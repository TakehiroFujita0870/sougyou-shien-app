from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json

import pytest

from nebula.founder_graph import EgressPolicy, Idea, Status
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_idea_write import PostgresIdeaWriteService
from nebula.founder_graph_write import (
    GraphWriteError,
    GraphWriteNotFoundError,
    IdempotencyConflictError,
    InMemoryGraphWriteService,
    RevisionConflictError,
    payload_fingerprint,
)


OWNER = "idea-write-owner-fixture"


def _idea(identity: str = "idea-root", **changes) -> Idea:
    values = {
        "id": identity,
        "owner_id": OWNER,
        "title": "Original idea",
        "summary": "Research summary",
        "description": "Original description",
        "source_text": "Original local source text",
        "status": Status.ACTIVE,
        "egress_policy": EgressPolicy.LOCAL_ONLY,
    }
    values.update(changes)
    return Idea(**values)


def _record(value, label: str, *, element_id: str | None = None):
    return {
        "element_id": element_id or f"archive:{value.id}",
        "record_type": "node",
        "labels": [label, "FounderGraphSearchable"] if label == "Idea" else [label],
        "properties": node_properties(value),
    }


class FakeCursor:
    """Synthetic DB-API cursor for append-only Idea command behavior."""

    def __init__(self, *ideas: Idea, isolation: str = "read committed"):
        self.records = [_record(idea, "Idea") for idea in ideas]
        self.runtime_nodes = []
        self.runtime_relationships = []
        self.runtime_receipts = []
        self.isolation = isolation
        self.calls = []
        self.rows = []
        self.savepoints = {}
        self.fail_relationship_insert = False

    def _visible_nodes(self):
        by_element = {row["element_id"]: deepcopy(row) for row in self.records}
        for row in self.runtime_nodes:
            by_element[row["element_id"]] = deepcopy(row["record"])
        return list(by_element.values())

    def execute(self, sql, params=()):
        normalized = " ".join(sql.lower().split())
        self.calls.append((sql, deepcopy(params)))
        self.rows = []
        if "pg_advisory_xact_lock" in normalized:
            return self
        if normalized == "select current_setting('transaction_isolation')":
            self.rows = [(self.isolation,)]
        elif normalized.startswith("savepoint "):
            name = normalized.split()[-1]
            self.savepoints[name] = deepcopy((self.runtime_nodes, self.runtime_relationships, self.runtime_receipts))
        elif normalized.startswith("rollback to savepoint "):
            name = normalized.split()[-1]
            self.runtime_nodes, self.runtime_relationships, self.runtime_receipts = deepcopy(self.savepoints[name])
        elif normalized.startswith("release savepoint "):
            self.savepoints.pop(normalized.split()[-1], None)
        elif normalized == "select operation,fingerprint,receipt::text from nebula_graph.runtime_receipts where owner_id=%s and idempotency_key=%s":
            owner_id, key = params
            self.rows = [
                {**row, "receipt": json.dumps(row["receipt"])}
                for row in self.runtime_receipts
                if row["owner_id"] == owner_id and row["idempotency_key"] == key
            ]
        elif "from nebula_graph.read_nodes" in normalized and "foundergraphaudit" in normalized:
            owner_id, key = params
            self.rows = [
                {"element_id": row["element_id"], "record": json.dumps(row)}
                for row in self._visible_nodes()
                if row["properties"].get("owner_id") == owner_id
                and "FounderGraphAudit" in row["labels"]
                and row["properties"].get("idempotency_key") == key
            ]
        elif "with recursive target as" in normalized:
            owner_id, target_id = params["owner_id"], params["node_id"]
            idea_rows = []
            for record in self._visible_nodes():
                props = record["properties"]
                if props.get("owner_id") == owner_id and props.get("node_type") == "idea":
                    idea_rows.append({
                        "element_id": record["element_id"],
                        "labels": record["labels"],
                        "id": props["id"],
                        "owner_id": props["owner_id"],
                        "node_type": props["node_type"],
                        "status": props["status"],
                        "revision": props["revision"],
                        "supersedes_id": props.get("supersedes_id"),
                        "egress_policy": props["egress_policy"],
                        "payload_json": props["payload_json"],
                        "depth": 0,
                    })
            if any(row["id"] == target_id for row in idea_rows):
                self.rows = idea_rows
        elif "record->'properties'->>'node_type'='idea'" in normalized:
            owner_id, identity = params
            self.rows = [
                {"element_id": row["element_id"]}
                for row in self._visible_nodes()
                if row["properties"].get("owner_id") == owner_id
                and row["properties"].get("node_type") == "idea"
                and row["properties"].get("id") == identity
            ][:2]
        elif normalized.startswith("select record->'properties'->>'id' from nebula_graph.read_nodes"):
            owner_id, identities = params
            self.rows = [
                {"id": row["properties"]["id"]}
                for row in self._visible_nodes()
                if row["properties"].get("owner_id") == owner_id
                and row["properties"].get("id") in identities
            ]
        elif normalized.startswith("select element_id from nebula_graph.read_nodes where element_id=any"):
            wanted = set(params[0])
            self.rows = [
                (row["element_id"],)
                for row in self._visible_nodes()
                if row["element_id"] in wanted
            ]
        elif normalized.startswith("select element_id from nebula_graph.read_relationships"):
            wanted, owner_id, identities = set(params[0]), params[1], set(params[2])
            self.rows = [
                {"element_id": row["element_id"]}
                for row in self.runtime_relationships
                if row["element_id"] in wanted
                or row["record"]["properties"].get("owner_id") == owner_id
                and row["record"]["properties"].get("id") in identities
            ]
        elif normalized.startswith("insert into nebula_graph.runtime_nodes"):
            element_id, raw = params
            self.runtime_nodes.append({"element_id": element_id, "record": json.loads(raw)})
        elif normalized.startswith("insert into nebula_graph.runtime_relationships"):
            if self.fail_relationship_insert:
                raise RuntimeError("synthetic relationship insert failure")
            element_id, raw = params
            self.runtime_relationships.append({"element_id": element_id, "record": json.loads(raw)})
        elif normalized.startswith("insert into nebula_graph.runtime_receipts"):
            owner_id, key, operation, fingerprint, raw = params
            self.runtime_receipts.append({
                "owner_id": owner_id,
                "idempotency_key": key,
                "operation": operation,
                "fingerprint": fingerprint,
                "receipt": json.loads(raw),
            })
        else:
            raise AssertionError(f"unexpected SQL in FakeCursor: {sql}")
        return self

    def fetchall(self):
        return deepcopy(self.rows)


def _write(cursor: FakeCursor) -> PostgresIdeaWriteService:
    return PostgresIdeaWriteService(cursor, OWNER)


def _visible_ideas(cursor: FakeCursor) -> dict[str, Idea]:
    from nebula.founder_graph_neo4j_idea import decode_persisted_idea

    result = {}
    for record in cursor._visible_nodes():
        props = record["properties"]
        if props.get("owner_id") == OWNER and props.get("node_type") == "idea":
            result[props["id"]] = decode_persisted_idea({
                "id": props["id"],
                "owner_id": props["owner_id"],
                "node_type": props["node_type"],
                "revision": props["revision"],
                "payload_json": props["payload_json"],
            }, owner_id=OWNER)
    return result


def test_idea_edit_appends_immutable_successor_and_replays_from_receipt_or_audit():
    original = _idea()
    cursor = FakeCursor(original)
    writer = _write(cursor)
    args = {
        "idea_id": original.id,
        "title": "Corrected title",
        "description": original.description,
        "expected_revision": 0,
        "idempotency_key": "idea-edit-1",
    }

    receipt = writer.revise_idea(**args)
    assert receipt.operation == "revise_idea" and receipt.revision == 1 and not receipt.replayed
    expected_id = f"idea_{sha256(f'{OWNER}:revise_idea:idea-edit-1'.encode()).hexdigest()[:32]}"
    assert receipt.target_id == expected_id
    ideas = _visible_ideas(cursor)
    successor = ideas[receipt.target_id]
    assert successor.title == "Corrected title"
    assert successor.summary == original.summary
    assert successor.description == original.description
    assert successor.source_text == original.source_text
    assert successor.supersedes_id == original.id
    assert successor.provenance.operation == "revise_idea"
    assert successor.provenance.target_id == successor.id
    assert successor.provenance.source_id == original.id
    assert successor.provenance.idempotency_key == "idea-edit-1"
    assert ideas[original.id] == original
    audit = next(
        row["record"]["properties"]
        for row in cursor.runtime_nodes
        if "FounderGraphAudit" in row["record"]["labels"]
    )
    assert audit["payload_fingerprint"] == payload_fingerprint(
        "revise_idea", original.id, "Corrected title", original.description, 0, OWNER,
    )
    assert len(cursor.runtime_relationships) == 1
    edge = cursor.runtime_relationships[0]["record"]
    assert edge["type"] == "SUPERSEDES"
    assert edge["start_node_element_id"] == cursor.runtime_nodes[0]["element_id"]
    assert edge["end_node_element_id"] == f"archive:{original.id}"

    before = (len(cursor.runtime_nodes), len(cursor.runtime_relationships), len(cursor.runtime_receipts))
    replay = writer.revise_idea(**args)
    assert replay.replayed and replay.target_id == receipt.target_id
    assert (len(cursor.runtime_nodes), len(cursor.runtime_relationships), len(cursor.runtime_receipts)) == before

    cursor.runtime_receipts.clear()
    imported_audit_replay = writer.revise_idea(**args)
    assert imported_audit_replay.replayed and imported_audit_replay.target_id == receipt.target_id
    assert (len(cursor.runtime_nodes), len(cursor.runtime_relationships), len(cursor.runtime_receipts)) == (
        before[0], before[1], 0,
    )


def test_description_change_clears_only_successor_summary_and_keeps_source():
    original = _idea(identity="idea-description")
    cursor = FakeCursor(original)
    receipt = _write(cursor).revise_idea(
        idea_id=original.id,
        title=original.title,
        description="Changed description",
        expected_revision=0,
        idempotency_key="idea-description-edit",
    )
    ideas = _visible_ideas(cursor)
    assert ideas[receipt.target_id].summary == ""
    assert ideas[receipt.target_id].source_text == original.source_text
    assert ideas[original.id].summary == original.summary
    assert ideas[original.id].description == original.description


def test_archive_and_restore_match_memory_status_rules_and_keep_every_revision():
    original = _idea(identity="idea-lifecycle", status=Status.DRAFT)
    cursor = FakeCursor(original)
    writer = _write(cursor)
    memory = InMemoryGraphWriteService(OWNER)
    memory.put_node(original, idempotency_key="idea-lifecycle-memory-seed")
    archived = writer.archive_idea(
        original.id, expected_revision=0, idempotency_key="idea-archive-1",
    )
    expected_archive = memory.archive_idea(
        original.id, expected_revision=0, idempotency_key="idea-archive-1",
    )
    assert (archived.target_id, archived.revision) == (expected_archive.target_id, expected_archive.revision)
    assert archived.operation == "archive_idea" and archived.revision == 1
    ideas = _visible_ideas(cursor)
    assert ideas[original.id] == original
    assert ideas[archived.target_id].status is Status.ARCHIVED
    assert ideas[archived.target_id].source_text == original.source_text

    with pytest.raises(GraphWriteNotFoundError):
        writer.archive_idea(
            archived.target_id, expected_revision=1, idempotency_key="idea-archive-again",
        )
    restored = writer.restore_idea(
        archived.target_id, expected_revision=1, idempotency_key="idea-restore-1",
    )
    expected_restore = memory.restore_idea(
        expected_archive.target_id, expected_revision=1, idempotency_key="idea-restore-1",
    )
    assert (restored.target_id, restored.revision) == (expected_restore.target_id, expected_restore.revision)
    ideas = _visible_ideas(cursor)
    assert restored.operation == "restore_idea" and restored.revision == 2
    assert ideas[restored.target_id].status is Status.DRAFT
    assert ideas[restored.target_id].supersedes_id == archived.target_id
    assert ideas[archived.target_id].status is Status.ARCHIVED
    with pytest.raises(GraphWriteNotFoundError):
        writer.restore_idea(
            restored.target_id, expected_revision=2, idempotency_key="idea-restore-again",
        )


def test_stale_revision_and_idempotency_conflict_append_nothing():
    original = _idea(identity="idea-stale")
    cursor = FakeCursor(original)
    writer = _write(cursor)
    first = writer.revise_idea(
        idea_id=original.id,
        title="First revision",
        description=original.description,
        expected_revision=0,
        idempotency_key="idea-stale-first",
    )
    before = (len(cursor.runtime_nodes), len(cursor.runtime_relationships), len(cursor.runtime_receipts))
    with pytest.raises(RevisionConflictError):
        writer.revise_idea(
            idea_id=original.id,
            title="Stale revision",
            description=original.description,
            expected_revision=0,
            idempotency_key="idea-stale-second",
        )
    with pytest.raises(IdempotencyConflictError):
        writer.revise_idea(
            idea_id=original.id,
            title="Different title",
            description=original.description,
            expected_revision=0,
            idempotency_key="idea-stale-first",
        )
    assert first.revision == 1
    assert (len(cursor.runtime_nodes), len(cursor.runtime_relationships), len(cursor.runtime_receipts)) == before


def test_failure_after_node_insert_rolls_back_the_entire_delta_to_savepoint():
    cursor = FakeCursor(_idea(identity="idea-rollback"))
    cursor.fail_relationship_insert = True
    before = (len(cursor.runtime_nodes), len(cursor.runtime_relationships), len(cursor.runtime_receipts))
    with pytest.raises(GraphWriteError):
        _write(cursor).revise_idea(
            idea_id="idea-rollback",
            title="Must roll back",
            description="Original description",
            expected_revision=0,
            idempotency_key="idea-rollback-edit",
        )
    assert (len(cursor.runtime_nodes), len(cursor.runtime_relationships), len(cursor.runtime_receipts)) == before
    assert any(sql.lower().startswith("rollback to savepoint") for sql, _ in cursor.calls)


def test_owner_lock_is_first_statement_and_repeatable_read_is_rejected():
    cursor = FakeCursor(_idea(), isolation="repeatable read")
    with pytest.raises(GraphWriteError):
        _write(cursor).revise_idea(
            idea_id="idea-root",
            title="No write",
            description="Original description",
            expected_revision=0,
            idempotency_key="idea-isolation",
        )
    assert len(cursor.calls) == 2
    assert "pg_advisory_xact_lock" in cursor.calls[0][0]
    assert cursor.calls[1][0] == "SELECT current_setting('transaction_isolation')"
    assert not cursor.runtime_nodes and not cursor.runtime_relationships and not cursor.runtime_receipts
