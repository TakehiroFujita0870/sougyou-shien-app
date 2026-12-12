"""Append-only Postgres writes for canonical Claim and source-grounded Evidence."""
from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256
from typing import Any, Callable

from .founder_graph import Claim, ContentChunk, EgressPolicy, Evidence, NodeType, SourceRevision
from .founder_graph_neo4j_codec import node_properties
from .founder_graph_postgres_asset_write import (
    _SELECT_AUDIT,
    _SELECT_RECEIPT,
    _audit_receipt,
    _decode_receipt,
    _receipt_json,
    _runtime_element_id,
)
from .founder_graph_postgres_idea_workspace import PostgresIdeaCommandWorkspace
from .founder_graph_postgres_write_common import append_runtime_delta, runtime_node_record
from .founder_graph_write import (
    GraphWriteError,
    GraphWriteNotFoundError,
    IdempotencyConflictError,
    InMemoryGraphWriteService,
    WriteReceipt,
)


_NODE_ELEMENTS = """SELECT element_id,record->'properties'->>'id' AS id
FROM nebula_graph.read_nodes
WHERE record->'properties'->>'owner_id'=%s
  AND record->'properties'->>'id'=ANY(%s::text[])
ORDER BY element_id"""
_SOURCE_CHUNK_EDGE = """SELECT r.element_id,r.source_element_id,r.target_element_id,
       r.record->>'record_type' AS record_type,
       r.record->>'start_node_element_id' AS record_source_element_id,
       r.record->>'end_node_element_id' AS record_target_element_id,
       r.record->>'type' AS relation_type,
       r.record->'properties'->>'id' AS relation_id,
       r.record->'properties'->>'owner_id' AS relation_owner_id,
       s.record->'properties'->>'id' AS source_id,
       s.record->'properties'->>'owner_id' AS source_owner_id,
       t.record->'properties'->>'id' AS target_id,
       t.record->'properties'->>'owner_id' AS target_owner_id
FROM nebula_graph.read_relationships r
JOIN nebula_graph.read_nodes s ON s.element_id=r.source_element_id
JOIN nebula_graph.read_nodes t ON t.element_id=r.target_element_id
WHERE r.record->>'type'='HAS_CHUNK'
  AND (r.record->'properties'->>'owner_id' IS NULL
       OR r.record->'properties'->>'owner_id'=%s)
  AND s.record->'properties'->>'owner_id'=%s
  AND s.record->'properties'->>'id'=%s
  AND t.record->'properties'->>'owner_id'=%s
  AND t.record->'properties'->>'id'=%s
ORDER BY r.element_id
LIMIT 2"""
_NODE_LABELS = {
    NodeType.CLAIM: ("Claim",),
    NodeType.EVIDENCE: ("Evidence",),
}


def _field(row: Any, index: int, name: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(name)
    return row[index]


class PostgresCitationWriteService:
    """Owner-bound port for append_claim and capture_evidence commands.

    The caller owns the transaction and its commit or rollback. Every mutation
    reuses InMemoryGraphWriteService for validation, then appends the resulting
    nodes, edges, audit, and receipt inside one savepoint.
    """

    def __init__(self, cursor: Any, owner_id: str) -> None:
        if not callable(getattr(cursor, "execute", None)) or not callable(getattr(cursor, "fetchall", None)):
            raise TypeError("a DB-API cursor is required")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id is required")
        self._cursor = cursor
        self.owner_id = owner_id.strip()
        self.workspace = PostgresIdeaCommandWorkspace(cursor, self.owner_id)
        self._savepoint = 0

    def get_node(self, node_id: str) -> Any | None:
        """Read one owner-scoped node through the shared strict decoder."""
        return self.workspace.get_node(node_id)

    def put_node(
        self,
        node: Any,
        *,
        idempotency_key: str,
        expected_revision: int | None = None,
        operation: str = "put_node",
        actor: str = "local-owner",
    ) -> WriteReceipt:
        if not isinstance(node, Claim) or operation not in {"put_node", "append_claim"}:
            raise GraphWriteError("Postgres citation writer only accepts Claim put_node/append_claim")
        return self._write(
            key=idempotency_key,
            operation=operation,
            expected_target_id=node.id,
            expected_target_type=NodeType.CLAIM.value,
            expected_revision=node.revision,
            actor=actor,
            command=lambda engine: engine.put_node(
                node,
                idempotency_key=idempotency_key,
                expected_revision=expected_revision,
                operation=operation,
                actor=actor,
            ),
            prepare=lambda engine: self._prepare_claim(engine, node.id),
        )

    def capture_evidence(
        self,
        claim_id: str,
        content_chunk_id: str,
        *,
        polarity: Any = None,
        confidence: float = 1.0,
        egress_policy: Any = EgressPolicy.LOCAL_ONLY,
        idempotency_key: str,
        actor: str = "local-owner",
    ) -> WriteReceipt:
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise GraphWriteError("idempotency_key is invalid")
        expected_id = "evidence-" + sha256(
            (self.owner_id + ":" + idempotency_key).encode("utf-8")
        ).hexdigest()[:24]

        def prepare(engine: InMemoryGraphWriteService) -> None:
            claim = self.workspace.get_node(claim_id)
            if not isinstance(claim, Claim) or claim.owner_id != self.owner_id:
                raise GraphWriteNotFoundError("claim does not exist")
            chunk = self.workspace.get_node(content_chunk_id)
            if not isinstance(chunk, ContentChunk) or chunk.owner_id != self.owner_id:
                raise GraphWriteNotFoundError("content chunk does not exist")
            revision = self.workspace.get_node(chunk.source_revision_id)
            if not isinstance(revision, SourceRevision) or revision.owner_id != self.owner_id:
                raise GraphWriteNotFoundError("content chunk does not exist")
            self.workspace.load_evidence_lineages((claim_id, content_chunk_id))
            self.workspace.seed_engine(engine)
            self._require_source_chunk_edge(content_chunk_id)
            engine._structural_edges.append((chunk.source_revision_id, "HAS_CHUNK", chunk.id))
            return None

        def command(engine: InMemoryGraphWriteService) -> WriteReceipt:
            return engine.capture_evidence(
                claim_id,
                content_chunk_id,
                polarity=polarity,
                confidence=confidence,
                egress_policy=egress_policy,
                idempotency_key=idempotency_key,
                actor=actor,
            )

        return self._write(
            key=idempotency_key,
            operation="capture_evidence",
            expected_target_id=expected_id,
            expected_target_type=NodeType.EVIDENCE.value,
            expected_revision=1,
            actor=actor,
            command=command,
            prepare=prepare,
        )

    def _write(
        self,
        *,
        key: str,
        operation: str,
        expected_target_id: str,
        expected_target_type: str,
        expected_revision: int,
        actor: str,
        command: Callable[[InMemoryGraphWriteService], WriteReceipt],
        prepare: Callable[[InMemoryGraphWriteService], Any],
    ) -> WriteReceipt:
        self.workspace.ensure_write_transaction()
        if not isinstance(key, str) or not key.strip() or len(key) > 256:
            raise GraphWriteError("idempotency_key is invalid")
        self._savepoint += 1
        savepoint = f"nebula_citation_write_{self._savepoint}"
        try:
            self._cursor.execute(f"SAVEPOINT {savepoint}")
        except Exception:
            raise GraphWriteError("citation transaction savepoint could not be created") from None

        try:
            prior = self._prior_receipt(key)
            engine = InMemoryGraphWriteService(self.owner_id)
            if prior is not None:
                engine._idempotency[key] = prior
            else:
                prepare(engine)

            before_ids = {node.id for node in engine.nodes()}
            before_edges = len(engine.structural_edges())
            before_audits = len(engine.audit_events())
            receipt = command(engine)
            self._validate_receipt(
                receipt,
                key=key,
                operation=operation,
                target_id=expected_target_id,
                target_type=expected_target_type,
                revision=expected_revision,
            )
            if receipt.replayed:
                self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
                return receipt

            added = tuple(node for node in engine.nodes() if node.id not in before_ids)
            edges = engine.structural_edges()[before_edges:]
            audits = engine.audit_events()[before_audits:]
            expected_node_type = Claim if operation in {"put_node", "append_claim"} else Evidence
            if (
                len(added) != 1
                or not isinstance(added[0], expected_node_type)
                or added[0].id != receipt.target_id
                or len(audits) != 1
            ):
                raise GraphWriteError("citation command produced an invalid append set")
            audit = audits[0]
            if (
                audit.owner_id != self.owner_id
                or audit.actor != actor
                or audit.operation != operation
                or audit.target_id != receipt.target_id
                or audit.target_type != receipt.target_type
                or audit.idempotency_key != key
                or not isinstance(audit.payload_fingerprint, str)
                or len(audit.payload_fingerprint) != 64
            ):
                raise GraphWriteError("citation audit does not match its receipt")

            if expected_node_type is Claim and edges:
                raise GraphWriteError("Claim command produced an unexpected relationship")
            if expected_node_type is Evidence:
                evidence = added[0]
                expected_edges = ((evidence.id, "EVIDENCE_FROM", evidence.content_chunk_id),)
                if edges != expected_edges:
                    raise GraphWriteError("Evidence command produced an invalid source edge")

            node_records = tuple(
                runtime_node_record(
                    self.owner_id,
                    node.id,
                    _NODE_LABELS[node.node_type],
                    node_properties(node),
                )
                for node in added
            )
            relationships = self._relationship_records(added, edges)
            append_runtime_delta(
                self._cursor,
                self.owner_id,
                nodes=node_records,
                relationships=relationships,
                receipt=receipt,
                audit=audit,
            )
            self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
            return receipt
        except GraphWriteError:
            self._rollback_savepoint(savepoint)
            raise
        except Exception:
            self._rollback_savepoint(savepoint)
            raise GraphWriteError("citation write could not be completed") from None

    def _validate_receipt(
        self,
        receipt: WriteReceipt,
        *,
        key: str,
        operation: str,
        target_id: str,
        target_type: str,
        revision: int,
    ) -> None:
        if (
            not isinstance(receipt, WriteReceipt)
            or receipt.operation != operation
            or receipt.target_id != target_id
            or receipt.target_type != target_type
            or receipt.revision != revision
            or receipt.idempotency_key != key
            or receipt.source_revision_id is not None
            or receipt.content_chunk_ids != ()
        ):
            raise IdempotencyConflictError("citation receipt does not match the retried command")

    def _prior_receipt(self, key: str) -> tuple[str, WriteReceipt] | None:
        self._cursor.execute(_SELECT_RECEIPT, (self.owner_id, key))
        receipt_rows = self._cursor.fetchall()
        if len(receipt_rows) > 1:
            raise GraphWriteError("persisted citation receipt is ambiguous")
        runtime: tuple[str, WriteReceipt] | None = None
        if receipt_rows:
            row = receipt_rows[0]
            operation = _field(row, 0, "operation")
            fingerprint = _field(row, 1, "fingerprint")
            receipt = _decode_receipt(_field(row, 2, "receipt"), key=key)
            if (
                operation != receipt.operation
                or type(fingerprint) is not str
                or len(fingerprint) != 64
                or receipt.replayed
            ):
                raise GraphWriteError("persisted citation receipt is invalid")
            runtime = (fingerprint, receipt)

        self._cursor.execute(_SELECT_AUDIT, (self.owner_id, key))
        audit_rows = self._cursor.fetchall()
        if len(audit_rows) > 1:
            raise GraphWriteError("persisted citation audit is ambiguous")
        imported: tuple[str, WriteReceipt] | None = None
        if audit_rows:
            imported = _audit_receipt(
                _field(audit_rows[0], 1, "record"), owner_id=self.owner_id, key=key,
            )
        if runtime and imported and (
            runtime[0] != imported[0]
            or _receipt_json(runtime[1]) != _receipt_json(imported[1])
        ):
            raise GraphWriteError("runtime citation receipt and audit do not agree")
        return runtime or imported

    def _prepare_claim(self, engine: InMemoryGraphWriteService, claim_id: str) -> None:
        self.workspace.get_node(claim_id)
        self.workspace.seed_engine(engine)

    def _require_source_chunk_edge(self, content_chunk_id: str) -> None:
        chunk = self.workspace.get_node(content_chunk_id)
        if not isinstance(chunk, ContentChunk) or not isinstance(chunk.source_revision_id, str):
            raise GraphWriteError("content chunk source lineage is invalid")
        self._cursor.execute(
            _SOURCE_CHUNK_EDGE,
            (self.owner_id, self.owner_id, chunk.source_revision_id, self.owner_id, chunk.id),
        )
        rows = self._cursor.fetchall()
        if len(rows) != 1:
            raise GraphWriteError("content chunk source lineage is invalid")
        row = rows[0]
        edge_id = _field(row, 0, "element_id")
        source_element_id = _field(row, 1, "source_element_id")
        target_element_id = _field(row, 2, "target_element_id")
        if (
            not isinstance(edge_id, str)
            or not edge_id
            or _field(row, 3, "record_type") != "relationship"
            or _field(row, 4, "record_source_element_id") != source_element_id
            or _field(row, 5, "record_target_element_id") != target_element_id
            or _field(row, 6, "relation_type") != "HAS_CHUNK"
            or (
                _field(row, 7, "relation_id") is not None
                and (not isinstance(_field(row, 7, "relation_id"), str)
                     or not _field(row, 7, "relation_id"))
            )
            or (
                _field(row, 8, "relation_owner_id") is not None
                and _field(row, 8, "relation_owner_id") != self.owner_id
            )
            or _field(row, 9, "source_id") != chunk.source_revision_id
            or _field(row, 10, "source_owner_id") != self.owner_id
            or _field(row, 11, "target_id") != chunk.id
            or _field(row, 12, "target_owner_id") != self.owner_id
        ):
            raise GraphWriteError("content chunk source lineage is invalid")

    def _relationship_records(self, added: tuple[Any, ...], edges: tuple[tuple[str, str, str], ...]):
        if not edges:
            return ()
        added_ids = {node.id for node in added}
        external_ids = sorted({
            identity
            for source_id, _relation, target_id in edges
            for identity in (source_id, target_id)
            if identity not in added_ids
        })
        element_by_id = {
            node.id: _runtime_element_id("node", self.owner_id, node.id)
            for node in added
        }
        if external_ids:
            self._cursor.execute(_NODE_ELEMENTS, (self.owner_id, external_ids))
            rows = self._cursor.fetchall()
            for row in rows:
                element_id = _field(row, 0, "element_id")
                identity = _field(row, 1, "id")
                if (
                    not isinstance(element_id, str)
                    or not element_id
                    or identity not in external_ids
                    or identity in element_by_id
                ):
                    raise GraphWriteError("citation relationship endpoint is ambiguous")
                element_by_id[identity] = element_id
            if any(identity not in element_by_id for identity in external_ids):
                raise GraphWriteError("citation relationship endpoint is missing")

        relationships = []
        for source_id, relation_type, target_id in edges:
            source_element_id = element_by_id.get(source_id)
            target_element_id = element_by_id.get(target_id)
            if not source_element_id or not target_element_id:
                raise GraphWriteError("citation relationship endpoint is missing")
            relation_id = _runtime_element_id(
                "relationship", self.owner_id, f"{relation_type}:{source_id}:{target_id}",
            )
            relationships.append({
                "element_id": relation_id,
                "record_type": "relationship",
                "type": relation_type,
                "start_node_element_id": source_element_id,
                "end_node_element_id": target_element_id,
                "properties": {"id": relation_id, "owner_id": self.owner_id},
            })
        return tuple(relationships)

    def _rollback_savepoint(self, savepoint: str) -> None:
        try:
            self._cursor.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
        except Exception:
            raise GraphWriteError("citation transaction could not be safely rolled back") from None


__all__ = ["PostgresCitationWriteService"]
