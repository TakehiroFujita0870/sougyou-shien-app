"""Append-only Postgres port for the existing initial Idea and Source captures.

The caller owns the authenticated, owner-scoped READ COMMITTED transaction and
its commit or rollback. Domain validation and receipt creation stay in
InMemoryGraphWriteService; Postgres is the only durable store.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Any

from .founder_graph import (
    ContentChunk,
    Idea,
    NodeType,
    Source,
    SourceRevision,
    validate_source_revision_history,
)
from .founder_graph_neo4j_codec import node_properties
from .founder_graph_neo4j_idea import decode_persisted_idea
from .founder_graph_source_decode import (
    _EMBEDDING_PROPERTY_KINDS,
    decode_source_chain_record,
)
from .founder_graph_write import (
    AuditEvent,
    GraphWriteError,
    IdempotencyConflictError,
    InMemoryGraphWriteService,
    NodeAlreadyExistsError,
    WriteReceipt,
    capture_idea_payload_fingerprint,
    payload_fingerprint,
)
from .founder_graph_postgres_asset_write import (
    _INSERT_NODE,
    _INSERT_RECEIPT,
    _INSERT_RELATIONSHIP,
    _SELECT_AUDIT,
    _SELECT_ID_COLLISIONS,
    _SELECT_ISOLATION,
    _SELECT_NODE_ELEMENT_COLLISIONS,
    _SELECT_RECEIPT,
    _SELECT_RELATIONSHIP_COLLISIONS,
    _audit_receipt,
    _decode_receipt,
    _field,
    _json_object,
    _node_record,
    _receipt_json,
    _runtime_element_id,
)


_SELECT_OWNER_NODE_IDS = """SELECT element_id,record::text FROM nebula_graph.read_nodes
WHERE record->'properties'->>'owner_id'=%s
AND record->'properties'->>'id'=ANY(%s::text[]) ORDER BY element_id"""
_NODE_LABELS = {
    NodeType.IDEA: "Idea",
    NodeType.SOURCE: "Source",
    NodeType.SOURCE_REVISION: "SourceRevision",
    NodeType.CONTENT_CHUNK: "ContentChunk",
}


@dataclass(frozen=True, slots=True)
class _CapturePlan:
    receipt: WriteReceipt
    nodes: tuple[Any, ...]
    edges: tuple[tuple[str, str, str], ...]
    audit: AuditEvent

    @property
    def fingerprint(self) -> str:
        return self.audit.payload_fingerprint


def _capture_plan(
    owner_id: str,
    command: Callable[[InMemoryGraphWriteService], WriteReceipt],
    *,
    operation: str,
) -> _CapturePlan:
    """Use the existing domain engine as a throwaway command workspace.

    This is the only access point to its private maps: they are inspected only
    to derive the transaction's append set, never used as durable state.
    """
    engine = InMemoryGraphWriteService(owner_id)
    receipt = command(engine)
    nodes = tuple(engine._nodes.values())
    edges = tuple(engine._structural_edges)
    if operation == "capture_idea":
        # Older Idea-capture engines return the source and chunk IDs but omit
        # their lineage edges. Validate them with the existing repair planner
        # before committing the nodes, links and receipt in one transaction.
        edges += engine.preview_source_chain_repair().edges_to_add
    audits = tuple(engine._audit)
    if (
        receipt.operation != operation
        or receipt.replayed
        or len(audits) != 1
        or audits[0].operation != operation
        or audits[0].owner_id != owner_id
        or audits[0].idempotency_key != receipt.idempotency_key
        or audits[0].target_id != receipt.target_id
        or audits[0].target_type != receipt.target_type
        or not nodes
        or any(getattr(node, "owner_id", None) != owner_id for node in nodes)
    ):
        raise GraphWriteError("capture command produced an invalid workspace")
    expected_node_types = (
        {NodeType.IDEA, NodeType.SOURCE, NodeType.SOURCE_REVISION, NodeType.CONTENT_CHUNK}
        if operation == "capture_idea"
        else {NodeType.SOURCE, NodeType.SOURCE_REVISION, NodeType.CONTENT_CHUNK}
    )
    if any(getattr(node, "node_type", None) not in expected_node_types for node in nodes):
        raise GraphWriteError("capture command produced an unsupported node")
    by_id = {node.id: node for node in nodes}
    if len(by_id) != len(nodes) or any(chunk_id not in by_id for chunk_id in receipt.content_chunk_ids):
        raise GraphWriteError("capture command produced duplicate or missing identities")
    if not all(isinstance(by_id[chunk_id], ContentChunk) for chunk_id in receipt.content_chunk_ids):
        raise GraphWriteError("capture receipt contains a non-chunk identity")
    if receipt.source_revision_id not in by_id or not isinstance(by_id[receipt.source_revision_id], SourceRevision):
        raise GraphWriteError("capture receipt has no matching SourceRevision")
    return _CapturePlan(receipt, nodes, edges, audits[0])


def _capture_audit_record(
    raw: Any,
    *,
    owner_id: str,
    key: str,
) -> tuple[str, WriteReceipt, bool]:
    """Decode an imported Neo4j audit, including the source-chain receipt refs."""
    fingerprint, basic_receipt = _audit_receipt(raw, owner_id=owner_id, key=key)
    envelope = _json_object(raw)
    props = _json_object(envelope.get("properties")) if envelope else None
    if props is None:
        raise GraphWriteError("persisted capture audit is invalid")
    source_revision_id = props.get("source_revision_id")
    raw_chunk_ids = props.get("content_chunk_ids")
    refs_missing = source_revision_id is None and raw_chunk_ids is None
    if refs_missing:
        return fingerprint, basic_receipt, True
    if (
        not isinstance(source_revision_id, str)
        or not source_revision_id
        or not isinstance(raw_chunk_ids, (list, tuple))
        or not all(isinstance(item, str) and item for item in raw_chunk_ids)
        or len(raw_chunk_ids) != len(set(raw_chunk_ids))
    ):
        raise GraphWriteError("persisted capture audit references are invalid")
    receipt = WriteReceipt(
        basic_receipt.operation,
        basic_receipt.target_id,
        basic_receipt.target_type,
        basic_receipt.revision,
        key,
        source_revision_id=source_revision_id,
        content_chunk_ids=tuple(raw_chunk_ids),
    )
    return fingerprint, receipt, False


def _same_receipt(left: WriteReceipt, right: WriteReceipt) -> bool:
    return _receipt_json(left) == _receipt_json(right)


def _node_row(record: Any, *, owner_id: str, expected_id: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    envelope = _json_object(record)
    props = _json_object(envelope.get("properties")) if envelope else None
    if (
        envelope is None
        or envelope.get("record_type") != "node"
        or not isinstance(envelope.get("element_id"), str)
        or not isinstance(envelope.get("labels"), (list, tuple))
        or props is None
        or props.get("owner_id") != owner_id
        or props.get("id") != expected_id
    ):
        raise GraphWriteError("persisted capture node is invalid")
    return envelope["element_id"], envelope, props


def _validate_legacy_idea_source(
    rows: Sequence[Any],
    *,
    owner_id: str,
    idea_id: str,
    source_id: str,
    revision_id: str,
    expected_fingerprint: str,
    chunks: tuple[ContentChunk, ...],
) -> dict[str, tuple[str, Any]]:
    by_id: dict[str, tuple[str, Any]] = {}
    for row in rows:
        element_id, raw = _field(row, 0, "element_id"), _field(row, 1, "record")
        _, envelope, props = _node_row(raw, owner_id=owner_id, expected_id=props_id(raw))
        node_id = props["id"]
        if node_id in by_id:
            raise GraphWriteError("persisted capture identity is duplicated")
        by_id[node_id] = (element_id, envelope)
    if not {idea_id, source_id, revision_id} <= set(by_id):
        raise GraphWriteError("legacy capture source chain is incomplete")

    _, idea_envelope, idea_props = _node_row(by_id[idea_id][1], owner_id=owner_id, expected_id=idea_id)
    if "Idea" not in idea_envelope["labels"] or idea_props.get("node_type") != NodeType.IDEA.value:
        raise GraphWriteError("legacy capture Idea is invalid")
    idea = decode_persisted_idea(
        {
            "id": idea_props.get("id"),
            "owner_id": idea_props.get("owner_id"),
            "node_type": idea_props.get("node_type"),
            "revision": idea_props.get("revision"),
            "payload_json": idea_props.get("payload_json"),
        },
        owner_id=owner_id,
        expected_id=idea_id,
    )
    expected_idea_properties = node_properties(idea)
    idea_extra_properties = set(idea_props) - set(expected_idea_properties)
    if (
        not idea_extra_properties <= set(_EMBEDDING_PROPERTY_KINDS)
        or set(idea_props) - idea_extra_properties != set(expected_idea_properties)
        or any(
            idea_props.get(name) != value
            for name, value in expected_idea_properties.items()
            if name != "payload_json"
        )
    ):
        raise GraphWriteError("legacy capture Idea scalar properties are inconsistent")

    source = decode_source_chain_record(
        {"element_id": by_id[source_id][0], "record": by_id[source_id][1]},
        owner_id=owner_id,
    )
    revision = decode_source_chain_record(
        {"element_id": by_id[revision_id][0], "record": by_id[revision_id][1]},
        owner_id=owner_id,
    )
    if (
        not isinstance(source, Source)
        or not isinstance(revision, SourceRevision)
        or source.current_revision_id != revision.id
        or revision.source_id != source.id
        or capture_idea_payload_fingerprint(idea, source, revision, chunks, owner_id) != expected_fingerprint
    ):
        raise GraphWriteError("legacy capture payload does not match its source chain")
    return by_id


def props_id(raw: Any) -> str:
    envelope = _json_object(raw)
    props = _json_object(envelope.get("properties")) if envelope else None
    node_id = props.get("id") if props else None
    if not isinstance(node_id, str) or not node_id:
        raise GraphWriteError("persisted capture node identity is invalid")
    return node_id


def _legacy_chunks_match(actual: ContentChunk, expected: ContentChunk) -> bool:
    return (
        actual.owner_id == expected.owner_id
        and actual.source_revision_id == expected.source_revision_id
        and actual.id == expected.id
        and actual.ordinal == expected.ordinal
        and actual.char_start == expected.char_start
        and actual.char_end == expected.char_end
        and actual.text == expected.text
        and actual.text_hash == expected.text_hash
        and actual.egress_policy is expected.egress_policy
        and actual.status is expected.status
    )


def _legacy_backfill_artifacts(
    owner_id: str,
    key: str,
    actor: str,
    receipt: WriteReceipt,
) -> tuple[str, str, dict[str, Any]]:
    digest = sha256(f"{owner_id}:{key}:capture_idea_chunk_backfill".encode("utf-8")).hexdigest()[:32]
    audit_id = f"audit_backfill_{digest}"
    audit_key = f"capture_idea_chunk_backfill:{digest}"
    audit_fingerprint = payload_fingerprint(
        "capture_idea_chunk_backfill", receipt.source_revision_id,
        receipt.content_chunk_ids, owner_id,
    )
    properties = {
        "id": audit_id,
        "owner_id": owner_id,
        "actor": actor,
        "operation": "capture_idea_chunk_backfill",
        "target_id": receipt.target_id,
        "target_type": NodeType.IDEA.value,
        "revision": receipt.revision,
        "idempotency_key": audit_key,
        "payload_fingerprint": audit_fingerprint,
        "source_revision_id": receipt.source_revision_id,
        "content_chunk_ids": list(receipt.content_chunk_ids),
    }
    element_id = _runtime_element_id("node", owner_id, audit_id)
    return audit_key, audit_fingerprint, _node_record(element_id, ("FounderGraphAudit",), properties)


class PostgresCaptureWriteService:
    """Initial Idea and Source capture methods compatible with McpWriteSurface.

    The caller authenticates and sets owner/RLS context before construction.
    Every write uses the shared owner advisory lock as its first SQL statement,
    then verifies READ COMMITTED before any record read. This class never opens
    connections or commits the caller's transaction.
    """

    def __init__(self, cursor: Any, owner_id: str) -> None:
        if not callable(getattr(cursor, "execute", None)) or not callable(getattr(cursor, "fetchall", None)):
            raise TypeError("a DB-API cursor is required")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id is required")
        self._cursor = cursor
        self.owner_id = owner_id.strip()
        self._savepoint = 0

    def capture_idea(
        self,
        idea: Idea,
        source: Source,
        source_revision: SourceRevision,
        *,
        idempotency_key: str,
        actor: str = "local-owner",
    ) -> WriteReceipt:
        if (
            not isinstance(idea, Idea)
            or idea.revision != 0
            or idea.supersedes_id is not None
            or not isinstance(source, Source)
            or not isinstance(source_revision, SourceRevision)
        ):
            raise GraphWriteError("Postgres capture port accepts only an initial Idea and Source chain")
        validate_source_revision_history(source, (source_revision,))
        plan = _capture_plan(
            self.owner_id,
            lambda engine: engine.capture_idea(
                idea, source, source_revision, idempotency_key=idempotency_key, actor=actor,
            ),
            operation="capture_idea",
        )
        return self._write(plan, actor=actor)

    def capture_source(
        self,
        source: Source,
        source_revision: SourceRevision,
        *,
        idempotency_key: str,
        actor: str = "local-owner",
    ) -> WriteReceipt:
        plan = _capture_plan(
            self.owner_id,
            lambda engine: engine.capture_source(
                source, source_revision, idempotency_key=idempotency_key, actor=actor,
            ),
            operation="capture_source",
        )
        return self._write(plan, actor=actor)

    def _read_prior(
        self,
        plan: _CapturePlan,
    ) -> tuple[tuple[str, WriteReceipt] | None, tuple[str, WriteReceipt, bool] | None]:
        key = plan.receipt.idempotency_key
        self._cursor.execute(_SELECT_RECEIPT, (self.owner_id, key))
        receipt_rows = self._cursor.fetchall()
        if len(receipt_rows) > 1:
            raise GraphWriteError("persisted capture receipt is ambiguous")
        runtime_prior = None
        if receipt_rows:
            row = receipt_rows[0]
            operation = _field(row, 0, "operation")
            fingerprint = _field(row, 1, "fingerprint")
            receipt = _decode_receipt(_field(row, 2, "receipt"), key=key)
            if receipt.operation != operation or type(fingerprint) is not str or len(fingerprint) != 64:
                raise GraphWriteError("persisted capture receipt is invalid")
            runtime_prior = (fingerprint, receipt)

        self._cursor.execute(_SELECT_AUDIT, (self.owner_id, key))
        audit_rows = self._cursor.fetchall()
        if len(audit_rows) > 1:
            raise GraphWriteError("persisted capture audit is ambiguous")
        imported_prior = None
        if audit_rows:
            imported_prior = _capture_audit_record(
                _field(audit_rows[0], 1, "record"), owner_id=self.owner_id, key=key,
            )
        if runtime_prior and imported_prior:
            if runtime_prior[0] != imported_prior[0] or not _same_receipt(runtime_prior[1], imported_prior[1]):
                raise GraphWriteError("runtime capture receipt and audit do not agree")
        return runtime_prior, imported_prior

    def _check_prior(
        self,
        plan: _CapturePlan,
        runtime_prior: tuple[str, WriteReceipt] | None,
        imported_prior: tuple[str, WriteReceipt, bool] | None,
        *,
        actor: str,
    ) -> WriteReceipt | None:
        prior_fingerprint, prior_receipt = runtime_prior or (
            (imported_prior[0], imported_prior[1]) if imported_prior is not None else (None, None)
        )
        if prior_receipt is None:
            return None
        if prior_fingerprint != plan.fingerprint:
            raise IdempotencyConflictError("idempotency key was reused with a different payload")
        expected = plan.receipt
        if (
            prior_receipt.operation != expected.operation
            or prior_receipt.target_id != expected.target_id
            or prior_receipt.target_type != expected.target_type
            or prior_receipt.revision != expected.revision
        ):
            raise IdempotencyConflictError("capture receipt does not match the retried command")
        refs_missing = bool(imported_prior and imported_prior[2])
        if refs_missing:
            if expected.operation != "capture_idea":
                raise GraphWriteError("legacy capture receipt is missing source-chain references")
            self._backfill_legacy_idea(plan, actor=actor)
            prior_receipt = expected
        elif (
            prior_receipt.source_revision_id != expected.source_revision_id
            or prior_receipt.content_chunk_ids != expected.content_chunk_ids
        ):
            raise IdempotencyConflictError("capture receipt references do not match the retry")
        return WriteReceipt(
            prior_receipt.operation,
            prior_receipt.target_id,
            prior_receipt.target_type,
            prior_receipt.revision,
            prior_receipt.idempotency_key,
            replayed=True,
            source_revision_id=expected.source_revision_id,
            content_chunk_ids=expected.content_chunk_ids,
        )

    def _backfill_legacy_idea(self, plan: _CapturePlan, *, actor: str) -> None:
        idea = next(node for node in plan.nodes if isinstance(node, Idea))
        source = next(node for node in plan.nodes if isinstance(node, Source))
        revision = next(node for node in plan.nodes if isinstance(node, SourceRevision))
        chunks = tuple(node for node in plan.nodes if isinstance(node, ContentChunk))
        ids = (idea.id, source.id, revision.id, *(chunk.id for chunk in chunks))
        self._cursor.execute(_SELECT_OWNER_NODE_IDS, (self.owner_id, list(ids)))
        rows = self._cursor.fetchall()
        stored = _validate_legacy_idea_source(
            rows,
            owner_id=self.owner_id,
            idea_id=idea.id,
            source_id=source.id,
            revision_id=revision.id,
            expected_fingerprint=plan.fingerprint,
            chunks=chunks,
        )
        expected_chunks = {chunk.id: chunk for chunk in chunks}
        existing_chunk_ids: set[str] = set()
        for chunk_id in expected_chunks:
            if chunk_id not in stored:
                continue
            element_id, record = stored[chunk_id]
            decoded = decode_source_chain_record(
                {"element_id": element_id, "record": record},
                owner_id=self.owner_id,
            )
            if not isinstance(decoded, ContentChunk) or not _legacy_chunks_match(decoded, expected_chunks[chunk_id]):
                raise GraphWriteError("legacy capture chunk conflicts with its deterministic identity")
            existing_chunk_ids.add(chunk_id)

        audit_key, audit_fingerprint, backfill_audit = _legacy_backfill_artifacts(
            self.owner_id, plan.receipt.idempotency_key, actor, plan.receipt,
        )
        self._cursor.execute(_SELECT_AUDIT, (self.owner_id, audit_key))
        audit_rows = self._cursor.fetchall()
        if len(audit_rows) > 1:
            raise GraphWriteError("legacy capture backfill audit is ambiguous")
        audit_exists = False
        if audit_rows:
            prior_fingerprint, prior_receipt = _audit_receipt(
                _field(audit_rows[0], 1, "record"), owner_id=self.owner_id, key=audit_key,
            )
            raw = _json_object(_field(audit_rows[0], 1, "record"))
            props = _json_object(raw.get("properties")) if raw else None
            if (
                prior_fingerprint != audit_fingerprint
                or prior_receipt.operation != "capture_idea_chunk_backfill"
                or prior_receipt.target_id != idea.id
                or prior_receipt.revision != plan.receipt.revision
                or props is None
                or props.get("source_revision_id") != revision.id
                or props.get("content_chunk_ids") != list(plan.receipt.content_chunk_ids)
            ):
                raise GraphWriteError("legacy capture backfill audit conflicts with its deterministic identity")
            audit_exists = True

        new_chunks = [chunk for chunk in chunks if chunk.id not in existing_chunk_ids]
        records = [
            _node_record(
                _runtime_element_id("node", self.owner_id, chunk.id),
                (_NODE_LABELS[NodeType.CONTENT_CHUNK],),
                node_properties(chunk),
            )
            for chunk in new_chunks
        ]
        if not audit_exists:
            records.append(backfill_audit)
        if not records:
            return
        logical_ids = [record["properties"]["id"] for record in records]
        self._cursor.execute(_SELECT_ID_COLLISIONS, (self.owner_id, logical_ids))
        if self._cursor.fetchall():
            raise NodeAlreadyExistsError("legacy capture backfill id is already registered")
        element_ids = [record["element_id"] for record in records]
        self._cursor.execute(_SELECT_NODE_ELEMENT_COLLISIONS, (element_ids,))
        if self._cursor.fetchall():
            raise NodeAlreadyExistsError("legacy capture backfill element id is already registered")
        self._insert_nodes(records)

    def _insert_nodes(self, records: Sequence[Mapping[str, Any]]) -> None:
        for record in records:
            self._cursor.execute(
                _INSERT_NODE,
                (
                    record["element_id"],
                    json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False),
                ),
            )

    def _write(self, plan: _CapturePlan, *, actor: str) -> WriteReceipt:
        key = plan.receipt.idempotency_key
        try:
            self._cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                ("nebula-write:" + self.owner_id,),
            )
        except Exception:
            raise GraphWriteError("capture transaction lock could not be acquired") from None
        try:
            self._cursor.execute(_SELECT_ISOLATION)
            rows = self._cursor.fetchall()
        except Exception:
            raise GraphWriteError("capture transaction isolation could not be verified") from None
        if len(rows) != 1 or str(_field(rows[0], 0, "current_setting")).lower() != "read committed":
            raise GraphWriteError("capture writes require READ COMMITTED isolation")

        self._savepoint += 1
        savepoint = f"nebula_capture_write_{self._savepoint}"
        try:
            self._cursor.execute(f"SAVEPOINT {savepoint}")
        except Exception:
            raise GraphWriteError("capture transaction savepoint could not be created") from None
        try:
            runtime_prior, imported_prior = self._read_prior(plan)
            replay = self._check_prior(plan, runtime_prior, imported_prior, actor=actor)
            if replay is not None:
                self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
                return replay

            audit_id = "audit_" + sha256(f"{self.owner_id}:{key}".encode("utf-8")).hexdigest()[:32]
            logical_ids = [node.id for node in plan.nodes] + [audit_id]
            self._cursor.execute(_SELECT_ID_COLLISIONS, (self.owner_id, logical_ids))
            if self._cursor.fetchall():
                raise NodeAlreadyExistsError("capture node id is already registered")

            records = [
                _node_record(
                    _runtime_element_id("node", self.owner_id, node.id),
                    (_NODE_LABELS[node.node_type],),
                    node_properties(node),
                )
                for node in plan.nodes
            ]
            audit_properties = {
                "id": audit_id,
                "owner_id": self.owner_id,
                "actor": plan.audit.actor,
                "operation": plan.receipt.operation,
                "target_id": plan.receipt.target_id,
                "target_type": plan.receipt.target_type,
                "revision": plan.receipt.revision,
                "idempotency_key": key,
                "payload_fingerprint": plan.fingerprint,
                "source_revision_id": plan.receipt.source_revision_id,
                "content_chunk_ids": list(plan.receipt.content_chunk_ids),
            }
            audit_record = _node_record(
                _runtime_element_id("node", self.owner_id, audit_id),
                ("FounderGraphAudit",),
                audit_properties,
            )
            records.append(audit_record)

            element_ids = [record["element_id"] for record in records]
            self._cursor.execute(_SELECT_NODE_ELEMENT_COLLISIONS, (element_ids,))
            if self._cursor.fetchall():
                raise NodeAlreadyExistsError("capture node element id is already registered")

            element_by_id = {
                node.id: _runtime_element_id("node", self.owner_id, node.id)
                for node in plan.nodes
            }
            relationships = []
            for source_id, edge_type, target_id in plan.edges:
                if source_id not in element_by_id or target_id not in element_by_id:
                    raise GraphWriteError("capture structural edge endpoint is missing")
                relationship_id = _runtime_element_id(
                    "relationship", self.owner_id, f"{edge_type}:{source_id}:{target_id}",
                )
                relationships.append({
                    "element_id": relationship_id,
                    "record_type": "relationship",
                    "type": edge_type,
                    "start_node_element_id": element_by_id[source_id],
                    "end_node_element_id": element_by_id[target_id],
                    "properties": {"id": relationship_id, "owner_id": self.owner_id},
                })
            if relationships:
                relation_ids = [relationship["element_id"] for relationship in relationships]
                self._cursor.execute(
                    _SELECT_RELATIONSHIP_COLLISIONS,
                    (relation_ids, self.owner_id, relation_ids),
                )
                if self._cursor.fetchall():
                    raise NodeAlreadyExistsError("capture relationship id is already registered")

            self._insert_nodes(records)
            for relationship in relationships:
                self._cursor.execute(
                    _INSERT_RELATIONSHIP,
                    (
                        relationship["element_id"],
                        json.dumps(relationship, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False),
                    ),
                )
            self._cursor.execute(
                _INSERT_RECEIPT,
                (
                    self.owner_id,
                    key,
                    plan.receipt.operation,
                    plan.fingerprint,
                    json.dumps(_receipt_json(plan.receipt), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False),
                ),
            )
            self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
            return plan.receipt
        except Exception as error:
            try:
                self._cursor.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
            except Exception:
                raise GraphWriteError("capture write rollback failed") from None
            if isinstance(error, (GraphWriteError, IdempotencyConflictError, NodeAlreadyExistsError)):
                raise
            raise GraphWriteError("capture write failed") from None


__all__ = ["PostgresCaptureWriteService"]
