from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import json

import pytest

from nebula.founder_graph import (
    Claim,
    ContentChunk,
    EgressPolicy,
    Evidence,
    EvidencePolarity,
    MaterialKind,
    NodeType,
    Source,
    SourceRevision,
    Status,
    build_content_chunks,
)
from nebula.founder_graph_mcp_write import McpWriteSurface
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_citation_write import PostgresCitationWriteService
from nebula.founder_graph_write import (
    GraphWriteError,
    GraphWriteNotFoundError,
    IdempotencyConflictError,
    RevisionConflictError,
)


OWNER = "citation-write-owner"
BODY = "Synthetic private source text used only by these tests."


def _node_record(node):
    label = {
        NodeType.CLAIM: "Claim",
        NodeType.SOURCE: "Source",
        NodeType.SOURCE_REVISION: "SourceRevision",
        NodeType.CONTENT_CHUNK: "ContentChunk",
    }[node.node_type]
    return {
        "element_id": f"fixture:{node.id}",
        "record_type": "node",
        "labels": [label],
        "properties": node_properties(node),
    }


def _source_records(*, old_revision: bool = False):
    if not old_revision:
        source = Source(
            owner_id=OWNER,
            id="source-1",
            title="Synthetic private source",
            kind=MaterialKind.WEB,
            locator="https://example.test/private-source",
            current_revision_id="revision-1",
            revision=1,
            egress_policy=EgressPolicy.LOCAL_ONLY,
        )
        revision = SourceRevision(
            owner_id=OWNER,
            id="revision-1",
            source_id=source.id,
            content=BODY,
            locator=source.locator,
            revision=1,
            egress_policy=EgressPolicy.LOCAL_ONLY,
        )
        revisions = (revision,)
    else:
        source = Source(
            owner_id=OWNER,
            id="source-1",
            title="Synthetic private source",
            kind=MaterialKind.WEB,
            locator="https://example.test/private-source",
            current_revision_id="revision-2",
            revision=2,
            egress_policy=EgressPolicy.LOCAL_ONLY,
        )
        first = SourceRevision(
            owner_id=OWNER,
            id="revision-1",
            source_id=source.id,
            content=BODY,
            locator=source.locator,
            revision=1,
            egress_policy=EgressPolicy.LOCAL_ONLY,
            status=Status.SUPERSEDED,
        )
        second = SourceRevision(
            owner_id=OWNER,
            id="revision-2",
            source_id=source.id,
            content="Current synthetic source summary.",
            locator=source.locator,
            revision=2,
            supersedes_id=first.id,
            egress_policy=EgressPolicy.LOCAL_ONLY,
        )
        revisions = (first, second)

    nodes = [source, *revisions]
    edges = []
    current = source.current_revision_id
    chunks = {}
    for revision in revisions:
        revision_chunks = build_content_chunks(revision, operation="capture_source")
        nodes.extend(revision_chunks)
        chunks[revision.id] = revision_chunks
        edges.append((source.id, "HAS_SOURCE_REVISION", revision.id))
        if revision.id == current:
            edges.append((source.id, "CURRENT_SOURCE_REVISION", revision.id))
        edges.extend((revision.id, "HAS_CHUNK", chunk.id) for chunk in revision_chunks)

    element_by_id = {node.id: f"fixture:{node.id}" for node in nodes}
    records = [_node_record(node) for node in nodes]
    relationships = []
    for index, (source_id, relation_type, target_id) in enumerate(edges):
        edge_id = f"fixture-edge:{index}"
        relationships.append({
            "element_id": edge_id,
            "source_element_id": element_by_id[source_id],
            "target_element_id": element_by_id[target_id],
            "record": {
                "element_id": edge_id,
                "record_type": "relationship",
                "type": relation_type,
                "start_node_element_id": element_by_id[source_id],
                "end_node_element_id": element_by_id[target_id],
                "properties": (
                    {} if relation_type == "HAS_CHUNK"
                    else {"id": edge_id, "owner_id": OWNER}
                ),
            },
        })
    old_chunks = chunks["revision-1"]
    return records, relationships, old_chunks[0]


class MemoryCursor:
    """Small DB-API cursor for owner-scoped append-only citation writes."""

    def __init__(self, *, records=(), relationships=(), isolation="read committed"):
        self.records = deepcopy(list(records))
        self.relationship_records = deepcopy(list(relationships))
        self.runtime_nodes = []
        self.runtime_relationships = []
        self.runtime_receipts = []
        self.isolation = isolation
        self.rows = []
        self.calls = []
        self.savepoints = {}
        self.fail_relationship_insert = False

    def _visible_nodes(self):
        return self.records + [
            {"element_id": row["element_id"], **deepcopy(row["record"])}
            for row in self.runtime_nodes
        ]

    def _visible_relationships(self):
        return self.relationship_records + [
            {
                "element_id": row["element_id"],
                "source_element_id": row["record"]["start_node_element_id"],
                "target_element_id": row["record"]["end_node_element_id"],
                "record": deepcopy(row["record"]),
            }
            for row in self.runtime_relationships
        ]

    def execute(self, sql, params=()):
        query = " ".join(sql.lower().split())
        values = tuple(params) if not isinstance(params, dict) else params
        self.calls.append((sql, deepcopy(params)))
        self.rows = []
        if "pg_advisory_xact_lock" in query:
            pass
        elif query == "select current_setting('transaction_isolation')":
            self.rows = [(self.isolation,)]
        elif query.startswith("savepoint "):
            name = query.split()[-1]
            self.savepoints[name] = deepcopy((self.runtime_nodes, self.runtime_relationships, self.runtime_receipts))
        elif query.startswith("rollback to savepoint "):
            self.runtime_nodes, self.runtime_relationships, self.runtime_receipts = deepcopy(
                self.savepoints[query.split()[-1]]
            )
        elif query.startswith("release savepoint "):
            self.savepoints.pop(query.split()[-1], None)
        elif "from nebula_graph.runtime_receipts" in query:
            owner, key = values
            self.rows = [
                {
                    "operation": row["operation"],
                    "fingerprint": row["fingerprint"],
                    "receipt": json.dumps(row["receipt"]),
                }
                for row in self.runtime_receipts
                if row["owner_id"] == owner and row["idempotency_key"] == key
            ]
        elif "from nebula_graph.read_nodes" in query and "foundergraphaudit" in query:
            owner, key = values
            self.rows = [
                {"element_id": row["element_id"], "record": json.dumps(row)}
                for row in self._visible_nodes()
                if row["properties"].get("owner_id") == owner
                and "FounderGraphAudit" in row["labels"]
                and row["properties"].get("idempotency_key") == key
            ]
        elif query.startswith("select element_id,record::text from nebula_graph.read_nodes"):
            owner, identity = values
            self.rows = [
                {"element_id": row["element_id"], "record": json.dumps(row)}
                for row in self._visible_nodes()
                if row["properties"].get("owner_id") == owner
                and row["properties"].get("id") == identity
            ][:2]
        elif "from nebula_graph.read_relationships r" in query and "has_chunk" in query:
            relation_owner, source_owner, source_id, target_owner, target_id = values
            by_element = {row["element_id"]: row for row in self._visible_nodes()}
            for edge in self._visible_relationships():
                record = edge["record"]
                source = by_element.get(edge["source_element_id"], {})
                target = by_element.get(edge["target_element_id"], {})
                source_props = source.get("properties", {})
                target_props = target.get("properties", {})
                edge_props = record.get("properties", {})
                if (
                    record.get("type") == "HAS_CHUNK"
                    and edge_props.get("owner_id") in {None, relation_owner}
                    and source_props.get("owner_id") == source_owner
                    and source_props.get("id") == source_id
                    and target_props.get("owner_id") == target_owner
                    and target_props.get("id") == target_id
                ):
                    self.rows.append({
                        "element_id": edge["element_id"],
                        "source_element_id": edge["source_element_id"],
                        "target_element_id": edge["target_element_id"],
                        "record_type": record.get("record_type"),
                        "record_source_element_id": record.get("start_node_element_id"),
                        "record_target_element_id": record.get("end_node_element_id"),
                        "relation_type": record.get("type"),
                        "relation_id": edge_props.get("id"),
                        "relation_owner_id": edge_props.get("owner_id"),
                        "source_id": source_props.get("id"),
                        "source_owner_id": source_props.get("owner_id"),
                        "target_id": target_props.get("id"),
                        "target_owner_id": target_props.get("owner_id"),
                    })
            self.rows = self.rows[:2]
        elif query.startswith("select element_id,record->'properties'->>'id' as id from nebula_graph.read_nodes"):
            owner, wanted = values
            self.rows = [
                {"element_id": row["element_id"], "id": row["properties"]["id"]}
                for row in self._visible_nodes()
                if row["properties"].get("owner_id") == owner
                and row["properties"].get("id") in wanted
            ]
        elif query.startswith("select record->'properties'->>'id' from nebula_graph.read_nodes"):
            owner, wanted = values
            self.rows = [
                (row["properties"]["id"],)
                for row in self._visible_nodes()
                if row["properties"].get("owner_id") == owner
                and row["properties"].get("id") in wanted
            ]
        elif query.startswith("select element_id from nebula_graph.read_nodes where element_id=any"):
            wanted = set(values[0])
            self.rows = [
                (row["element_id"],)
                for row in self._visible_nodes()
                if row["element_id"] in wanted
            ]
        elif query.startswith("select element_id from nebula_graph.read_relationships"):
            wanted, owner, logical_ids = set(values[0]), values[1], set(values[2])
            self.rows = [
                (row["element_id"],)
                for row in self._visible_relationships()
                if row["element_id"] in wanted
                or row["record"].get("properties", {}).get("owner_id") == owner
                and row["record"].get("properties", {}).get("id") in logical_ids
            ]
        elif query.startswith("insert into nebula_graph.runtime_nodes"):
            element_id, raw = values
            self.runtime_nodes.append({"element_id": element_id, "record": json.loads(raw)})
        elif query.startswith("insert into nebula_graph.runtime_relationships"):
            if self.fail_relationship_insert:
                raise RuntimeError("synthetic relationship insert failure")
            element_id, raw = values
            self.runtime_relationships.append({"element_id": element_id, "record": json.loads(raw)})
        elif query.startswith("insert into nebula_graph.runtime_receipts"):
            owner, key, operation, fingerprint, raw = values
            self.runtime_receipts.append({
                "owner_id": owner,
                "idempotency_key": key,
                "operation": operation,
                "fingerprint": fingerprint,
                "receipt": json.loads(raw),
            })
        else:
            raise AssertionError(f"unexpected SQL: {sql}")
        return self

    def fetchall(self):
        return deepcopy(self.rows)


def _counts(cursor):
    return len(cursor.runtime_nodes), len(cursor.runtime_relationships), len(cursor.runtime_receipts)


def _service(*, old_revision=False, claim_policy=EgressPolicy.LOCAL_ONLY):
    records, relationships, old_chunk = _source_records(old_revision=old_revision)
    claim = Claim(
        owner_id=OWNER,
        id="claim-1",
        text="Synthetic claim without source text in its receipt.",
        confidence=0.9,
        egress_policy=claim_policy,
    )
    records.append(_node_record(claim))
    cursor = MemoryCursor(records=records, relationships=relationships)
    return cursor, PostgresCitationWriteService(cursor, OWNER), claim, old_chunk


def test_mcp_append_claim_and_capture_evidence_replay_with_no_source_body_in_output():
    cursor, writer, _claim, _old_chunk = _service(claim_policy=EgressPolicy.SHAREABLE)
    surface = McpWriteSurface(writer)
    claim_args = {
        "text": "A shareable synthetic claim.",
        "confidence": 0.9,
        "egress_policy": "shareable",
        "idempotency_key": "mcp-claim-1",
    }

    claim_receipt = surface.call("append_claim", claim_args, owner_id=OWNER)
    claim_replay = surface.call("append_claim", claim_args, owner_id=OWNER)
    assert claim_receipt.target_type == NodeType.CLAIM.value
    assert claim_replay.replayed and claim_replay.target_id == claim_receipt.target_id
    loaded_claim = writer.get_node(claim_receipt.target_id)
    assert isinstance(loaded_claim, Claim) and loaded_claim.text == claim_args["text"]

    chunk = next(
        row for row in cursor.records
        if row["properties"].get("node_type") == NodeType.CONTENT_CHUNK.value
    )
    evidence_args = {
        "claim_id": claim_receipt.target_id,
        "content_chunk_id": chunk["properties"]["id"],
        "polarity": EvidencePolarity.SUPPORTS.value,
        "egress_policy": EgressPolicy.SHAREABLE.value,
        "idempotency_key": "mcp-evidence-1",
    }
    evidence_receipt = surface.call("capture_evidence", evidence_args, owner_id=OWNER)
    before = _counts(cursor)
    evidence_replay = surface.call("capture_evidence", evidence_args, owner_id=OWNER)

    assert evidence_receipt.target_type == NodeType.EVIDENCE.value
    assert evidence_replay.replayed and evidence_replay.target_id == evidence_receipt.target_id
    assert _counts(cursor) == before
    assert isinstance(writer.get_node(evidence_receipt.target_id), Evidence)
    evidence_record = next(
        row["record"] for row in cursor.runtime_nodes
        if row["record"]["properties"].get("id") == evidence_receipt.target_id
    )
    serialized = json.dumps((evidence_record, asdict(evidence_receipt)), ensure_ascii=False)
    assert BODY not in serialized
    assert json.loads(evidence_record["properties"]["payload_json"])["excerpt"] == ""
    assert len(cursor.runtime_relationships) == 1
    assert cursor.runtime_relationships[0]["record"]["type"] == "EVIDENCE_FROM"
    with pytest.raises(IdempotencyConflictError):
        writer.capture_evidence(
            evidence_args["claim_id"],
            evidence_args["content_chunk_id"],
            polarity=EvidencePolarity.CONTRADICTS,
            egress_policy=EgressPolicy.SHAREABLE,
            idempotency_key=evidence_args["idempotency_key"],
        )
    assert _counts(cursor) == before


def test_claim_expected_revision_and_same_key_changed_payload_are_fenced():
    cursor, writer, claim, _old_chunk = _service()
    with pytest.raises(RevisionConflictError):
        writer.put_node(
            Claim(owner_id=OWNER, id="new-claim", text="Synthetic", confidence=0.8),
            expected_revision=1,
            idempotency_key="claim-cas",
            operation="append_claim",
        )
    assert _counts(cursor) == (0, 0, 0)

    with pytest.raises(RevisionConflictError):
        writer.put_node(
            Claim(owner_id=OWNER, id=claim.id, text="Changed existing claim", confidence=0.9),
            expected_revision=1,
            idempotency_key="claim-existing-cas",
            operation="append_claim",
        )
    assert _counts(cursor) == (0, 0, 0)

    first = writer.put_node(
        Claim(owner_id=OWNER, id="claim-new", text="Original", confidence=0.8),
        expected_revision=0,
        idempotency_key="claim-same-key",
        operation="append_claim",
    )
    before = _counts(cursor)
    with pytest.raises(IdempotencyConflictError):
        writer.put_node(
            Claim(owner_id=OWNER, id="claim-new", text="Changed", confidence=0.8),
            expected_revision=0,
            idempotency_key="claim-same-key",
            operation="append_claim",
        )
    assert _counts(cursor) == before
    assert first.revision == 0
    assert isinstance(writer.get_node(claim.id), Claim)


def test_capture_evidence_rejects_missing_private_and_old_dependencies():
    cursor, writer, claim, old_chunk = _service()
    with pytest.raises(GraphWriteNotFoundError):
        writer.capture_evidence(
            "missing-claim", old_chunk.id, idempotency_key="missing-claim-evidence",
        )
    with pytest.raises(GraphWriteNotFoundError):
        writer.capture_evidence(
            claim.id, "missing-chunk", idempotency_key="missing-chunk-evidence",
        )
    with pytest.raises(GraphWriteError, match="shareable Evidence"):
        writer.capture_evidence(
            claim.id,
            old_chunk.id,
            egress_policy=EgressPolicy.SHAREABLE,
            idempotency_key="private-claim-evidence",
        )
    assert _counts(cursor) == (0, 0, 0)

    old_cursor, old_writer, current_claim, old_chunk = _service(old_revision=True)
    with pytest.raises(GraphWriteNotFoundError):
        old_writer.capture_evidence(
            current_claim.id, old_chunk.id, idempotency_key="old-source-evidence",
        )
    assert _counts(old_cursor) == (0, 0, 0)


def test_capture_evidence_requires_exact_source_chunk_edge_and_rolls_back_partial_insert():
    cursor, writer, claim, old_chunk = _service()
    cursor.relationship_records = [
        edge for edge in cursor.relationship_records
        if edge["record"]["type"] != "HAS_CHUNK"
    ]
    with pytest.raises(GraphWriteError, match="source lineage"):
        writer.capture_evidence(
            claim.id, old_chunk.id, idempotency_key="missing-source-edge",
        )
    assert _counts(cursor) == (0, 0, 0)

    cursor, writer, claim, old_chunk = _service()
    has_chunk = next(
        edge for edge in cursor.relationship_records
        if edge["record"]["type"] == "HAS_CHUNK"
    )
    has_chunk["record"]["properties"]["owner_id"] = "another-owner"
    with pytest.raises(GraphWriteError, match="source lineage"):
        writer.capture_evidence(
            claim.id, old_chunk.id, idempotency_key="foreign-source-edge",
        )
    assert _counts(cursor) == (0, 0, 0)

    cursor, writer, claim, old_chunk = _service()
    cursor.fail_relationship_insert = True
    with pytest.raises(GraphWriteError, match="could not be completed"):
        writer.capture_evidence(
            claim.id, old_chunk.id, idempotency_key="rollback-evidence",
        )
    assert _counts(cursor) == (0, 0, 0)
    assert any(sql.strip().lower().startswith("rollback to savepoint") for sql, _ in cursor.calls)


def test_imported_audit_replays_without_runtime_receipt():
    cursor, writer, claim, old_chunk = _service()
    receipt = writer.capture_evidence(
        claim.id, old_chunk.id, idempotency_key="audit-evidence",
    )
    cursor.runtime_receipts.clear()
    before_nodes = len(cursor.runtime_nodes)
    before_relationships = len(cursor.runtime_relationships)

    replay = writer.capture_evidence(
        claim.id, old_chunk.id, idempotency_key="audit-evidence",
    )

    assert replay.replayed and replay.target_id == receipt.target_id
    assert len(cursor.runtime_nodes) == before_nodes
    assert len(cursor.runtime_relationships) == before_relationships
    assert cursor.runtime_receipts == []
