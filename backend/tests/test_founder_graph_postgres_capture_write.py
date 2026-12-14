from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json

import pytest

from nebula.founder_graph import (
    ContentChunk,
    EgressPolicy,
    Idea,
    MaterialKind,
    Provenance,
    Source,
    SourceRevision,
)
from nebula.founder_graph_mcp_write import McpWriteError, McpWriteSurface
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_capture_write import PostgresCaptureWriteService
from nebula.founder_graph_source_decode import decode_source_chain_record
from nebula.founder_graph_write import (
    GraphWriteError,
    IdempotencyConflictError,
    InMemoryGraphWriteService,
    NodeAlreadyExistsError,
    payload_fingerprint,
)


OWNER = "owner-fixture"
NOW = datetime(2026, 12, 11, 8, 30, tzinfo=timezone.utc)
URL = "https://example.invalid/source"
BODY = "Synthetic source text for a repeatable chunk fixture."


def _provenance(operation: str, target: str, source: str, key: str) -> Provenance:
    return Provenance(
        actor="fixture",
        operation=operation,
        target_id=target,
        source_id=source,
        occurred_at=NOW,
        idempotency_key=key,
    )


def _bundle(operation="capture_source", key="capture-1", *, owner=OWNER, content=BODY):
    source_id = f"source-{key}"
    revision_id = f"source-revision-{key}"
    idea_id = f"idea-{key}"
    is_source_capture = operation == "capture_source"
    source = Source(
        owner_id=owner,
        id=source_id,
        title="Synthetic source",
        kind=MaterialKind.WEB if is_source_capture else MaterialKind.CONVERSATION,
        locator=URL if is_source_capture else None,
        current_revision_id=revision_id,
        revision=1,
        egress_policy=EgressPolicy.LOCAL_ONLY,
        created_at=NOW,
        provenance=_provenance(operation, source_id, revision_id, f"{key}:source"),
    )
    revision = SourceRevision(
        owner_id=owner,
        id=revision_id,
        source_id=source_id,
        content=content,
        locator=URL if is_source_capture else None,
        revision=1,
        egress_policy=source.egress_policy,
        retrieved_at=NOW,
        provenance=_provenance(operation, revision_id, revision_id, f"{key}:revision"),
    )
    idea = Idea(
        owner_id=owner,
        id=idea_id,
        title="Synthetic idea",
        summary="Short synthetic summary.",
        description="",
        source_text="",
        created_at=NOW,
        provenance=_provenance("capture_idea", idea_id, revision_id, key),
    )
    return idea, source, revision


def _record(element_id, labels, properties):
    return {
        "element_id": element_id,
        "record_type": "node",
        "labels": list(labels),
        "properties": properties,
    }


def _persisted_node(value):
    label = {
        "idea": "Idea",
        "source": "Source",
        "source_revision": "SourceRevision",
        "content_chunk": "ContentChunk",
    }[value.node_type.value]
    return _record(f"archive:{value.id}", [label], node_properties(value))


def _audit_node(event, receipt, *, include_refs=True):
    identity = "audit_" + sha256(f"{event.owner_id}:{event.idempotency_key}".encode()).hexdigest()[:32]
    properties = {
        "id": identity,
        "owner_id": event.owner_id,
        "actor": event.actor,
        "operation": event.operation,
        "target_id": event.target_id,
        "target_type": event.target_type,
        "revision": receipt.revision,
        "idempotency_key": event.idempotency_key,
        "payload_fingerprint": event.payload_fingerprint,
    }
    if include_refs:
        properties["source_revision_id"] = receipt.source_revision_id
        properties["content_chunk_ids"] = list(receipt.content_chunk_ids)
    return _record(f"archive:{identity}", ["FounderGraphAudit"], properties)


class FakeCursor:
    """DB-API test double for the caller-owned transaction boundary."""

    def __init__(self, records=(), relationships=()):
        self.records = deepcopy(list(records))
        self.relationship_records = deepcopy(list(relationships))
        self.runtime_nodes = []
        self.runtime_relationships = []
        self.runtime_receipts = []
        self.calls = []
        self.rows = []
        self.savepoints = {}
        self.isolation = "read committed"
        self.fail_receipt_insert = False
        self.commits = 0

    def _all_nodes(self):
        return self.records + [
            {"element_id": item["element_id"], **item["record"]}
            for item in self.runtime_nodes
        ]

    def execute(self, sql, params=()):
        query = " ".join(sql.lower().split())
        values = tuple(params)
        self.calls.append((sql, values))
        self.rows = []
        if query == "select current_setting('transaction_isolation')":
            self.rows = [(self.isolation,)]
        elif query.startswith("savepoint "):
            self.savepoints[query.split()[-1]] = deepcopy(
                (self.runtime_nodes, self.runtime_relationships, self.runtime_receipts)
            )
        elif query.startswith("rollback to savepoint "):
            saved = self.savepoints[query.split()[-1]]
            self.runtime_nodes, self.runtime_relationships, self.runtime_receipts = deepcopy(saved)
        elif query.startswith("release savepoint "):
            self.savepoints.pop(query.split()[-1], None)
        elif "from nebula_graph.runtime_receipts" in query:
            owner_id, key = values
            self.rows = [
                (item["operation"], item["fingerprint"], json.dumps(item["receipt"]))
                for item in self.runtime_receipts
                if item["owner_id"] == owner_id and item["idempotency_key"] == key
            ]
        elif "from nebula_graph.read_nodes" in query and "idempotency_key" in query:
            owner_id, key = values
            self.rows = [
                (item["element_id"], json.dumps(item))
                for item in self._all_nodes()
                if item.get("properties", {}).get("owner_id") == owner_id
                and "FounderGraphAudit" in item.get("labels", ())
                and item["properties"].get("idempotency_key") == key
            ]
        elif "from nebula_graph.read_nodes" in query and "element_id=any(%s::text[])" in query:
            wanted = set(values[0])
            self.rows = [(item["element_id"],) for item in self._all_nodes() if item["element_id"] in wanted]
        elif "from nebula_graph.read_nodes" in query and "id'=any(%s::text[])" in query:
            owner_id, wanted_values = values
            wanted = set(wanted_values)
            self.rows = [
                (item["element_id"], json.dumps(item))
                for item in self._all_nodes()
                if item.get("properties", {}).get("owner_id") == owner_id
                and item.get("properties", {}).get("id") in wanted
            ]
        elif "from nebula_graph.read_relationships" in query:
            wanted_ids, owner_id, wanted_logical_ids = set(values[0]), values[1], set(values[2])
            view = self.relationship_records + [
                {"element_id": item["element_id"], "record": item["record"]}
                for item in self.runtime_relationships
            ]
            self.rows = [
                (item["element_id"],)
                for item in view
                if item.get("element_id") in wanted_ids
                or item.get("record", {}).get("properties", {}).get("owner_id") == owner_id
                and item.get("record", {}).get("properties", {}).get("id") in wanted_logical_ids
            ]
        elif query.startswith("insert into nebula_graph.runtime_nodes"):
            element_id, raw = values
            self.runtime_nodes.append({"element_id": element_id, "record": json.loads(raw)})
        elif query.startswith("insert into nebula_graph.runtime_relationships"):
            element_id, raw = values
            self.runtime_relationships.append({"element_id": element_id, "record": json.loads(raw)})
        elif query.startswith("insert into nebula_graph.runtime_receipts"):
            if self.fail_receipt_insert:
                raise RuntimeError("synthetic receipt insertion failure")
            owner_id, key, operation, fingerprint, raw = values
            self.runtime_receipts.append({
                "owner_id": owner_id,
                "idempotency_key": key,
                "operation": operation,
                "fingerprint": fingerprint,
                "receipt": json.loads(raw),
            })
        return self

    def fetchall(self):
        return list(self.rows)

    def commit(self):
        self.commits += 1


def _counts(cursor):
    return (
        len(cursor.runtime_nodes),
        len(cursor.runtime_relationships),
        len(cursor.runtime_receipts),
    )


def test_mcp_capture_source_appends_full_initial_chain_and_returns_replay_safe_receipt():
    cursor = FakeCursor()
    writes = PostgresCaptureWriteService(cursor, OWNER)
    surface = McpWriteSurface(writes)
    args = {
        "url": URL,
        "title": "Synthetic public source",
        "summary": BODY,
        "idempotency_key": "mcp-source-1",
    }

    receipt = surface.call("capture_source", args, owner_id=OWNER)

    assert receipt.operation == "capture_source"
    assert receipt.target_type == "source"
    assert receipt.revision == 1
    assert receipt.source_revision_id
    assert receipt.content_chunk_ids
    assert len(cursor.runtime_nodes) == 3 + len(receipt.content_chunk_ids)
    assert {row["record"]["record_type"] for row in cursor.runtime_nodes} == {"node"}
    saved_by_type = {
        row["record"]["properties"]["node_type"]: row["record"]["properties"]
        for row in cursor.runtime_nodes
        if row["record"]["properties"].get("node_type")
    }
    assert set(saved_by_type) == {"source", "source_revision", "content_chunk"}
    assert saved_by_type["source"]["current_revision_id"] == receipt.source_revision_id
    assert saved_by_type["source_revision"]["id"] == receipt.source_revision_id
    assert {row["record"]["type"] for row in cursor.runtime_relationships} == {
        "HAS_SOURCE_REVISION", "CURRENT_SOURCE_REVISION", "HAS_CHUNK",
    }
    assert len(cursor.runtime_relationships) == 2 + len(receipt.content_chunk_ids)
    assert len(cursor.runtime_receipts) == 1
    assert cursor.runtime_receipts[0]["receipt"]["content_chunk_ids"] == list(receipt.content_chunk_ids)
    assert cursor.commits == 0
    assert "pg_advisory_xact_lock" in cursor.calls[0][0]
    assert cursor.calls[0][1] == ("nebula-write:" + OWNER,)
    assert cursor.calls[1][0] == "SELECT current_setting('transaction_isolation')"
    assert not any("update " in sql.lower() or "delete " in sql.lower() for sql, _ in cursor.calls)

    before = _counts(cursor)
    replay = surface.call("capture_source", args, owner_id=OWNER)
    assert replay.replayed
    assert replay.source_revision_id == receipt.source_revision_id
    assert replay.content_chunk_ids == receipt.content_chunk_ids
    assert _counts(cursor) == before


def test_mcp_capture_idea_appends_exact_domain_payload_and_runtime_retry_is_atomic():
    cursor = FakeCursor()
    writes = PostgresCaptureWriteService(cursor, OWNER)
    surface = McpWriteSurface(writes)
    args = {
        "title": "Synthetic idea",
        "summary": "A short synthetic summary.",
        "description": "Fixture only.",
        "source_text": BODY,
        "tags": ["test", "fixture"],
        "idempotency_key": "mcp-idea-1",
    }

    receipt = surface.call("capture_idea", args, owner_id=OWNER)

    assert receipt.operation == "capture_idea"
    assert receipt.target_type == "idea"
    assert receipt.source_revision_id
    assert receipt.content_chunk_ids
    rows = [item["record"] for item in cursor.runtime_nodes]
    assert len(rows) == 4 + len(receipt.content_chunk_ids)
    assert sum("Idea" in row["labels"] for row in rows) == 1
    assert sum("Source" in row["labels"] for row in rows) == 1
    assert sum("SourceRevision" in row["labels"] for row in rows) == 1
    assert sum("ContentChunk" in row["labels"] for row in rows) == len(receipt.content_chunk_ids)
    assert sum("FounderGraphAudit" in row["labels"] for row in rows) == 1
    assert sorted(item["record"]["type"] for item in cursor.runtime_relationships) == sorted([
        "CURRENT_SOURCE_REVISION", "HAS_SOURCE_REVISION", *(["HAS_CHUNK"] * len(receipt.content_chunk_ids)),
    ])
    before = _counts(cursor)

    replay = surface.call("capture_idea", args, owner_id=OWNER)

    assert replay.replayed
    assert replay.source_revision_id == receipt.source_revision_id
    assert replay.content_chunk_ids == receipt.content_chunk_ids
    assert _counts(cursor) == before

    changed = {**args, "summary": "Different"}
    with pytest.raises(McpWriteError) as error:
        surface.call("capture_idea", changed, owner_id=OWNER)
    assert error.value.code == "idempotency_conflict"
    assert _counts(cursor) == before


@pytest.mark.parametrize("operation", ["capture_idea", "capture_source"])
def test_imported_legacy_audit_replay_returns_source_and_chunk_references(operation):
    key = f"legacy-{operation}"
    idea, source, revision = _bundle(operation, key)
    engine = InMemoryGraphWriteService(OWNER)
    if operation == "capture_idea":
        receipt = engine.capture_idea(idea, source, revision, idempotency_key=key)
    else:
        receipt = engine.capture_source(source, revision, idempotency_key=key)
    archive = [
        _persisted_node(node)
        for node in engine._nodes.values()
    ]
    archive.append(_audit_node(engine.audit_events()[0], receipt))
    cursor = FakeCursor(archive)
    store = PostgresCaptureWriteService(cursor, OWNER)
    before = _counts(cursor)

    if operation == "capture_idea":
        replay = store.capture_idea(idea, source, revision, idempotency_key=key)
    else:
        replay = store.capture_source(source, revision, idempotency_key=key)

    assert replay.replayed
    assert replay.source_revision_id == receipt.source_revision_id
    assert replay.content_chunk_ids == receipt.content_chunk_ids
    assert _counts(cursor) == before


def test_legacy_idea_audit_without_chunk_references_appends_only_verified_missing_chunks():
    key = "legacy-idea-before-chunks"
    idea, source, revision = _bundle("capture_idea", key)
    engine = InMemoryGraphWriteService(OWNER)
    original = engine.capture_idea(idea, source, revision, idempotency_key=key)
    chunks = set(original.content_chunk_ids)
    archive = [
        _persisted_node(node)
        for node in engine._nodes.values()
        if node.id not in chunks
    ]
    archive.append(_audit_node(engine.audit_events()[0], original, include_refs=False))
    cursor = FakeCursor(archive)
    store = PostgresCaptureWriteService(cursor, OWNER)

    replay = store.capture_idea(idea, source, revision, idempotency_key=key)

    assert replay.replayed
    assert replay.source_revision_id == revision.id
    assert replay.content_chunk_ids == original.content_chunk_ids
    assert len(cursor.runtime_nodes) == len(original.content_chunk_ids) + 1
    backfill = [
        item["record"] for item in cursor.runtime_nodes
        if "FounderGraphAudit" in item["record"]["labels"]
    ]
    assert len(backfill) == 1
    assert backfill[0]["properties"]["operation"] == "capture_idea_chunk_backfill"
    assert backfill[0]["properties"]["source_revision_id"] == revision.id
    assert backfill[0]["properties"]["content_chunk_ids"] == list(original.content_chunk_ids)
    assert cursor.records == archive

    before = _counts(cursor)
    second_replay = store.capture_idea(idea, source, revision, idempotency_key=key)
    assert second_replay.replayed
    assert second_replay.source_revision_id == revision.id
    assert second_replay.content_chunk_ids == original.content_chunk_ids
    assert _counts(cursor) == before


def test_legacy_idea_backfill_completes_only_missing_chunks():
    key = "legacy-idea-partial-chunks"
    content = ("a" * 2500) + "\n\n" + ("b" * 2500)
    idea, source, revision = _bundle("capture_idea", key, content=content)
    engine = InMemoryGraphWriteService(OWNER)
    original = engine.capture_idea(idea, source, revision, idempotency_key=key)
    chunk_nodes = [
        node for node in engine._nodes.values() if isinstance(node, ContentChunk)
    ]
    assert len(chunk_nodes) == 2
    archive = [
        _persisted_node(node)
        for node in engine._nodes.values()
        if node.id not in set(original.content_chunk_ids[1:])
    ]
    archive.append(_audit_node(engine.audit_events()[0], original, include_refs=False))
    cursor = FakeCursor(archive)
    store = PostgresCaptureWriteService(cursor, OWNER)

    replay = store.capture_idea(idea, source, revision, idempotency_key=key)

    assert replay.replayed
    assert replay.content_chunk_ids == original.content_chunk_ids
    assert len(cursor.runtime_nodes) == 2
    restored_ids = {
        item["record"]["properties"]["id"] for item in cursor.runtime_nodes
        if item["record"]["properties"].get("node_type") == "content_chunk"
    }
    assert restored_ids == {original.content_chunk_ids[1]}


def test_legacy_idea_backfill_rejects_a_tampered_chunk_without_appending():
    key = "legacy-idea-tampered-chunk"
    idea, source, revision = _bundle("capture_idea", key)
    engine = InMemoryGraphWriteService(OWNER)
    original = engine.capture_idea(idea, source, revision, idempotency_key=key)
    expected_chunk = next(
        node for node in engine._nodes.values()
        if isinstance(node, ContentChunk)
    )
    tampered_chunk = replace(expected_chunk, text="Tampered synthetic body.", text_hash=None)
    archive = [
        _persisted_node(node)
        for node in engine._nodes.values()
        if not isinstance(node, ContentChunk)
    ]
    archive.extend((
        _persisted_node(tampered_chunk),
        _audit_node(engine.audit_events()[0], original, include_refs=False),
    ))
    cursor = FakeCursor(archive)
    store = PostgresCaptureWriteService(cursor, OWNER)

    with pytest.raises(GraphWriteError):
        store.capture_idea(idea, source, revision, idempotency_key=key)

    assert _counts(cursor) == (0, 0, 0)
    assert cursor.records == archive


def test_idempotency_key_is_owner_wide_across_capture_kinds():
    cursor = FakeCursor()
    store = PostgresCaptureWriteService(cursor, OWNER)
    idea, source, revision = _bundle("capture_idea", "shared-key")
    first = store.capture_idea(idea, source, revision, idempotency_key="shared-key")
    before = _counts(cursor)

    with pytest.raises(IdempotencyConflictError):
        _, source2, revision2 = _bundle("capture_source", "shared-key")
        store.capture_source(source2, revision2, idempotency_key="shared-key")

    assert first.operation == "capture_idea"
    assert _counts(cursor) == before


def test_foreign_owner_and_invalid_source_contract_fail_before_sql():
    cursor = FakeCursor()
    store = PostgresCaptureWriteService(cursor, OWNER)
    _, foreign_source, foreign_revision = _bundle("capture_source", "foreign", owner="other-owner")
    with pytest.raises(GraphWriteError):
        store.capture_source(foreign_source, foreign_revision, idempotency_key="foreign")
    assert cursor.calls == []

    _, source, revision = _bundle("capture_source", "bad-url")
    source = Source(
        owner_id=OWNER,
        id=source.id,
        title=source.title,
        kind=source.kind,
        locator="file:///private",
        current_revision_id=revision.id,
        revision=1,
        egress_policy=source.egress_policy,
        created_at=NOW,
        provenance=source.provenance,
    )
    revision = SourceRevision(
        owner_id=OWNER,
        id=revision.id,
        source_id=source.id,
        content=revision.content,
        locator="file:///private",
        revision=1,
        egress_policy=revision.egress_policy,
        retrieved_at=NOW,
        provenance=revision.provenance,
    )
    with pytest.raises(GraphWriteError):
        store.capture_source(source, revision, idempotency_key="bad-url")
    assert cursor.calls == []


def test_wrong_isolation_is_rejected_after_shared_owner_lock_and_before_reads():
    cursor = FakeCursor()
    cursor.isolation = "repeatable read"
    store = PostgresCaptureWriteService(cursor, OWNER)
    _, source, revision = _bundle("capture_source", "isolation")

    with pytest.raises(GraphWriteError, match="READ COMMITTED"):
        store.capture_source(source, revision, idempotency_key="isolation")

    assert len(cursor.calls) == 2
    assert "pg_advisory_xact_lock" in cursor.calls[0][0]
    assert cursor.calls[0][1] == ("nebula-write:" + OWNER,)
    assert cursor.calls[1][0] == "SELECT current_setting('transaction_isolation')"
    assert _counts(cursor) == (0, 0, 0)


def test_receipt_insert_failure_rolls_back_all_nodes_and_relationships_to_savepoint():
    cursor = FakeCursor()
    cursor.fail_receipt_insert = True
    store = PostgresCaptureWriteService(cursor, OWNER)
    _, source, revision = _bundle("capture_source", "force-rollback")

    with pytest.raises(GraphWriteError, match="capture write failed"):
        store.capture_source(source, revision, idempotency_key="force-rollback")

    assert _counts(cursor) == (0, 0, 0)
    assert any(sql.lower().startswith("rollback to savepoint") for sql, _ in cursor.calls)
    assert cursor.commits == 0


def test_archive_identity_collision_rejects_new_capture_without_mutation():
    _, source, revision = _bundle("capture_source", "collision")
    collision = _persisted_node(source)
    cursor = FakeCursor([collision])
    store = PostgresCaptureWriteService(cursor, OWNER)

    with pytest.raises(NodeAlreadyExistsError):
        store.capture_source(source, revision, idempotency_key="collision")

    assert _counts(cursor) == (0, 0, 0)
    assert cursor.records == [collision]


def test_persisted_runtime_capture_record_is_accepted_by_domain_read_decoders():
    cursor = FakeCursor()
    store = PostgresCaptureWriteService(cursor, OWNER)
    _, source, revision = _bundle("capture_source", "decode-write")
    receipt = store.capture_source(source, revision, idempotency_key="decode-write")
    persisted = {
        item["record"]["properties"]["id"]: item["record"]
        for item in cursor.runtime_nodes
        if item["record"]["properties"].get("node_type") in {"source", "source_revision", "content_chunk"}
    }
    for value in (source, revision):
        record = persisted[value.id]
        assert record["properties"] == node_properties(value)
        assert decode_source_chain_record(
            {"element_id": record["element_id"], "record": record},
            owner_id=OWNER,
        ) == value

    assert receipt.content_chunk_ids
    chunks = {
        item["record"]["properties"]["id"]: item["record"]
        for item in cursor.runtime_nodes
        if item["record"]["properties"].get("node_type") == "content_chunk"
    }
    for chunk_id in receipt.content_chunk_ids:
        assert chunk_id in chunks
        assert isinstance(
            decode_source_chain_record(
                {"element_id": chunks[chunk_id]["element_id"], "record": chunks[chunk_id]},
                owner_id=OWNER,
            ),
            ContentChunk,
        )
