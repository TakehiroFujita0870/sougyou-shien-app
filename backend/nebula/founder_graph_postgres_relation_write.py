"""Append-only Postgres writer for canonical RelationAssertion commands.

The caller supplies one owner-scoped READ COMMITTED transaction. This adapter
uses the in-memory command service only as the existing domain validator, then
appends the validated assertion, structural edges, audit, and receipt together.
It never opens a connection, commits, or rewrites an existing graph row.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, replace
import json
from typing import Any

from .founder_graph import (
    EgressPolicy,
    Idea,
    NodeType,
    RelationAssertion,
    Status,
    relation_assertion_structural_edges,
)
from .founder_graph_neo4j import Neo4jGraphGateway
from .founder_graph_neo4j_codec import node_properties
from .founder_graph_neo4j_write import PersistedNodeReference
from .founder_graph_postgres_asset_write import (
    _SELECT_AUDIT,
    _SELECT_RECEIPT,
    _asset_from_record,
    _audit_receipt,
    _decode_receipt,
    _receipt_json,
    _runtime_element_id,
)
from .founder_graph_postgres_brief_write import PostgresIdeaBriefWriteService
from .founder_graph_postgres_idea_workspace import (
    PostgresIdeaCommandWorkspace,
    _record_from_row,
    _row_mapping,
)
from .founder_graph_postgres_write_common import append_runtime_delta, runtime_node_record
from .founder_graph_write import (
    GraphWriteError,
    IdempotencyConflictError,
    InMemoryGraphWriteService,
    WriteReceipt,
    payload_fingerprint,
)


_NODE_BY_ID = """SELECT element_id,record::text FROM nebula_graph.read_nodes
WHERE record->'properties'->>'owner_id'=%s
  AND record->'properties'->>'id'=%s ORDER BY element_id LIMIT 2"""
_NODE_ELEMENT = """SELECT element_id FROM nebula_graph.read_nodes
WHERE record->'properties'->>'owner_id'=%s
  AND record->'properties'->>'id'=%s ORDER BY element_id LIMIT 2"""
_FAMILY_ROWS = """SELECT p->>'id' AS id,p->>'owner_id' AS owner_id,
       p->>'node_type' AS node_type,
       CASE WHEN p->>'revision' ~ '^[0-9]{1,9}$' THEN (p->>'revision')::integer END AS revision,
       p->>'status' AS status,p->>'assertion_family_id' AS assertion_family_id,
       p->>'supersedes_id' AS supersedes_id,p->>'payload_json' AS payload_json
FROM nebula_graph.read_nodes n
CROSS JOIN LATERAL (SELECT n.record->'properties' AS p) x
WHERE p->>'owner_id'=%s AND (n.record->'labels') ? 'RelationAssertion'
  AND p->>'assertion_family_id'=%s
ORDER BY CASE WHEN p->>'revision' ~ '^[0-9]{1,9}$' THEN (p->>'revision')::integer ELSE -1 END,
         p->>'id'
LIMIT %s"""
_SUPERSEDER_ROWS = """SELECT element_id,record::text FROM nebula_graph.read_nodes
WHERE record->'properties'->>'owner_id'=%s
  AND record->'properties'->>'node_type'=%s
  AND record->'properties'->>'supersedes_id'=%s
ORDER BY element_id LIMIT 3"""
_EVIDENCE_EDGE_ROWS = """SELECT e.record->>'type' AS edge_type,
       s.record->'properties'->>'id' AS source_id,
       t.record->'properties'->>'id' AS target_id
FROM nebula_graph.read_relationships e
JOIN nebula_graph.read_nodes s ON s.element_id=e.source_element_id
JOIN nebula_graph.read_nodes t ON t.element_id=e.target_element_id
WHERE s.record->'properties'->>'owner_id'=%s
  AND t.record->'properties'->>'owner_id'=%s
  AND (e.record->'properties'->>'owner_id' IS NULL
       OR e.record->'properties'->>'owner_id'=%s)
  AND ((e.record->>'type'='EVIDENCE_FROM'
        AND s.record->'properties'->>'id'=%s)
    OR (e.record->>'type'='HAS_CHUNK'
        AND t.record->'properties'->>'id'=%s))
ORDER BY e.element_id LIMIT 5"""
_MAX_ASSERTION_FAMILY = 500
_MAX_NODE_PAYLOAD_BYTES = 256 * 1024
@dataclass(frozen=True, slots=True)
class _RelationEndpointReference(PersistedNodeReference):
    """Typed minimum for graph anchors without a dedicated strict decoder."""

    status: Status = Status.ACTIVE
    egress_policy: EgressPolicy = EgressPolicy.LOCAL_ONLY
    supersedes_id: str | None = None


def _value(row: Any, index: int, name: str) -> Any:
    if isinstance(row, Mapping):
        if name in row:
            return row[name]
        return tuple(row.values())[index]
    return row[index]


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, (bytes, bytearray, memoryview)):
        value = bytes(value).decode("utf-8")
    if isinstance(value, str):
        if len(value.encode("utf-8")) > _MAX_NODE_PAYLOAD_BYTES:
            raise ValueError("payload is too large")
        value = json.loads(value)
    if not isinstance(value, Mapping):
        raise ValueError("payload is not an object")
    return dict(value)


def _assertion_from_row(row: Mapping[str, Any], *, owner_id: str) -> RelationAssertion:
    """Use the canonical persisted assertion decoder without creating a gateway."""
    decoder = type("_RelationAssertionDecoder", (), {"owner_id": owner_id})()
    try:
        return Neo4jGraphGateway._decode_relation_assertion_record(decoder, row)
    except Exception:
        raise GraphWriteError("persisted RelationAssertion is invalid") from None


class PostgresRelationWriteService:
    """Owner-bound persistent port compatible with RelationCandidateJobProcessor."""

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
        """Resolve one requested owner node using the existing strict decoders."""
        if not isinstance(node_id, str) or not node_id.strip() or len(node_id) > 200:
            raise GraphWriteError("node id is invalid")
        identity = node_id.strip()
        self.workspace.ensure_write_transaction()
        typed = self.workspace.get_node(identity)
        if typed is not None:
            return typed
        rows = self._rows(_NODE_BY_ID, (self.owner_id, identity))
        if len(rows) > 1:
            raise GraphWriteError("owner node identity is ambiguous")
        if not rows:
            return None
        try:
            element_id, envelope, properties = _record_from_row(rows[0])
            if properties.get("owner_id") != self.owner_id or properties.get("id") != identity:
                raise ValueError("node identity differs")
            node_type = NodeType(properties.get("node_type"))
            if node_type is NodeType.ASSET:
                return _asset_from_record(element_id, envelope, owner_id=self.owner_id)[0]
            if node_type is NodeType.RELATION_ASSERTION:
                if set(envelope.get("labels", ())) not in ({"RelationAssertion"}, {"RelationAssertion", "FounderGraphSearchable"}):
                    raise ValueError("RelationAssertion labels differ")
                return _assertion_from_row({
                    name: properties.get(name)
                    for name in (
                        "id", "owner_id", "node_type", "revision", "status",
                        "assertion_family_id", "supersedes_id", "payload_json",
                    )
                }, owner_id=self.owner_id)
            return self._endpoint_reference(node_type, properties, envelope.get("labels"))
        except GraphWriteError:
            raise
        except Exception:
            raise GraphWriteError("persisted relation endpoint is invalid") from None

    def get_current_idea_id(self, idea_lineage_root_id: str) -> str | None:
        """Resolve one bounded Idea family for candidate processor revalidation."""
        lineage = self.workspace.load_idea_lineage(idea_lineage_root_id)
        by_id = {idea.id: idea for idea in lineage if isinstance(idea, Idea)}
        root = by_id.get(idea_lineage_root_id)
        if root is None or root.owner_id != self.owner_id or root.supersedes_id is not None:
            return None
        current = root
        visited = {current.id}
        while True:
            children = [item for item in by_id.values() if item.supersedes_id == current.id]
            if len(children) > 1:
                return None
            if not children:
                return current.id
            child = children[0]
            if child.id in visited or child.revision != current.revision + 1:
                return None
            visited.add(child.id)
            current = child

    def get_latest_idea_brief(self, idea_lineage_root_id: str) -> Any | None:
        """Reuse the established Brief history reader on this same transaction."""
        return PostgresIdeaBriefWriteService(self._cursor, self.owner_id).latest(idea_lineage_root_id)

    def get_relation_assertion_family(self, family_id: str) -> tuple[RelationAssertion, ...]:
        if not isinstance(family_id, str) or not family_id.strip() or len(family_id) > 200:
            raise GraphWriteError("assertion family id is invalid")
        self.workspace.ensure_write_transaction()
        self._cursor.execute(_FAMILY_ROWS, (self.owner_id, family_id.strip(), _MAX_ASSERTION_FAMILY + 1))
        rows = tuple(_row_mapping(self._cursor, row) for row in self._cursor.fetchall())
        if len(rows) > _MAX_ASSERTION_FAMILY:
            raise GraphWriteError("RelationAssertion family exceeds its read bound")
        assertions = tuple(_assertion_from_row(row, owner_id=self.owner_id) for row in rows)
        if any(item.assertion_family_id != family_id.strip() for item in assertions):
            raise GraphWriteError("persisted RelationAssertion family differs")
        revisions = tuple(item.revision for item in assertions)
        if revisions != tuple(range(1, len(revisions) + 1)):
            raise GraphWriteError("RelationAssertion family history is ambiguous")
        if len({item.id for item in assertions}) != len(assertions):
            raise GraphWriteError("RelationAssertion family identity is ambiguous")
        return assertions

    def save_relation_assertion(
        self,
        assertion: RelationAssertion,
        *,
        expected_family_revision: int | None,
        idempotency_key: str,
        actor: str = "local-owner",
    ) -> WriteReceipt:
        if not isinstance(assertion, RelationAssertion) or assertion.owner_id != self.owner_id:
            raise GraphWriteError("save_relation_assertion requires an owner-scoped RelationAssertion")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key.strip()) > 256:
            raise GraphWriteError("idempotency_key is invalid")
        if not isinstance(actor, str) or not actor.strip():
            raise GraphWriteError("actor is invalid")
        self.workspace.ensure_write_transaction()
        key = idempotency_key.strip()
        fingerprint = self._fingerprint(assertion, expected_family_revision)
        self._savepoint += 1
        savepoint = f"nebula_relation_write_{self._savepoint}"
        try:
            self._cursor.execute(f"SAVEPOINT {savepoint}")
        except Exception:
            raise GraphWriteError("RelationAssertion savepoint could not be created") from None
        try:
            prior = self._prior_receipt(key)
            if prior is not None:
                prior_fingerprint, prior_receipt = prior
                if (
                    prior_fingerprint != fingerprint
                    or prior_receipt.operation != "save_relation_assertion"
                    or prior_receipt.target_id != assertion.id
                    or prior_receipt.target_type != NodeType.RELATION_ASSERTION.value
                    or prior_receipt.revision != assertion.revision
                ):
                    raise IdempotencyConflictError("idempotency key was reused with a different payload")
                self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
                return replace(prior_receipt, replayed=True)

            engine = self._command_engine(assertion)
            before_ids = set(engine._nodes)
            audit_count = len(engine.audit_events())
            receipt = engine.save_relation_assertion(
                assertion,
                expected_family_revision=expected_family_revision,
                idempotency_key=key,
                actor=actor,
            )
            added = tuple(node for identity, node in engine._nodes.items() if identity not in before_ids)
            audits = engine.audit_events()[audit_count:]
            if (
                receipt.replayed
                or receipt.operation != "save_relation_assertion"
                or receipt.target_id != assertion.id
                or receipt.target_type != NodeType.RELATION_ASSERTION.value
                or receipt.revision != assertion.revision
                or len(added) != 1 or added[0] != assertion
                or len(audits) != 1
            ):
                raise GraphWriteError("RelationAssertion command produced an invalid append set")
            audit = audits[0]
            if (
                audit.owner_id != self.owner_id
                or audit.actor != actor
                or audit.operation != receipt.operation
                or audit.target_id != receipt.target_id
                or audit.target_type != receipt.target_type
                or audit.idempotency_key != key
                or audit.payload_fingerprint != fingerprint
            ):
                raise GraphWriteError("RelationAssertion audit does not match its receipt")

            assertion_record = runtime_node_record(
                self.owner_id,
                assertion.id,
                ("RelationAssertion", "FounderGraphSearchable"),
                node_properties(assertion),
            )
            assertion_element_id = assertion_record["element_id"]
            edge_records = self._relationship_records(assertion, assertion_element_id)
            append_runtime_delta(
                self._cursor,
                self.owner_id,
                nodes=(assertion_record,),
                relationships=edge_records,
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
            raise GraphWriteError("RelationAssertion write could not be completed") from None

    @staticmethod
    def _fingerprint(assertion: RelationAssertion, expected_family_revision: int | None) -> str:
        intent = tuple(
            (field.name, getattr(assertion, field.name))
            for field in fields(RelationAssertion)
            if field.name != "valid_from"
        )
        return payload_fingerprint(
            "save_relation_assertion", intent, expected_family_revision, assertion.owner_id,
        )

    def _command_engine(self, assertion: RelationAssertion) -> InMemoryGraphWriteService:
        # Load only the Idea lineage, two assertion endpoints, referenced
        # Evidence lineages, the exact Brief history, and this assertion family.
        endpoint_nodes_list: list[Any] = []
        endpoint_ids: set[str] = set()
        for identity in (assertion.source_id, assertion.target_id):
            if identity not in endpoint_ids:
                endpoint_ids.add(identity)
                endpoint_nodes_list.append(self.get_node(identity))
        endpoint_nodes = tuple(endpoint_nodes_list)
        if any(node is None for node in endpoint_nodes):
            raise GraphWriteError("relation assertion endpoint does not exist")
        evidence_nodes: tuple[Any, ...] = ()
        if assertion.evidence_ids:
            evidence_nodes = self.workspace.load_evidence_lineages(assertion.evidence_ids)
        idea_nodes = tuple(node for node in endpoint_nodes if isinstance(node, Idea))
        if len(idea_nodes) > 1 and idea_nodes[0].id != idea_nodes[1].id:
            for idea in idea_nodes:
                self.workspace.load_idea_lineage(idea.id)
        elif idea_nodes:
            self.workspace.load_idea_lineage(idea_nodes[0].id)
        brief_history: tuple[Any, ...] = ()
        if idea_nodes:
            root_id = idea_nodes[0].id
            while True:
                idea = self.workspace.get_node(root_id)
                if not isinstance(idea, Idea) or idea.supersedes_id is None:
                    break
                root_id = idea.supersedes_id
            brief_reader = PostgresIdeaBriefWriteService(self._cursor, self.owner_id)
            brief_history = brief_reader._read_history(root_id)

        family = self.get_relation_assertion_family(assertion.assertion_family_id)
        prior_nodes: list[Any] = list(family)
        if assertion.supersedes_id and all(item.id != assertion.supersedes_id for item in family):
            predecessor = self.get_node(assertion.supersedes_id)
            if not isinstance(predecessor, RelationAssertion):
                raise GraphWriteError("RelationAssertion predecessor is missing")
            prior_nodes.append(predecessor)

        engine = InMemoryGraphWriteService(self.owner_id)
        self.workspace.seed_engine(engine, idea_briefs=brief_history)
        for node in (*endpoint_nodes, *evidence_nodes, *prior_nodes):
            if node is None or getattr(node, "owner_id", None) != self.owner_id:
                continue
            if node.id not in engine._nodes:
                engine._nodes[node.id] = node
                engine._node_history[node.id] = [node]
        self._seed_superseding_revisions(engine, (*endpoint_nodes, *evidence_nodes))
        self._seed_evidence_edges(engine, assertion.evidence_ids)
        return engine

    def _seed_superseding_revisions(
        self,
        engine: InMemoryGraphWriteService,
        nodes: Sequence[Any],
    ) -> None:
        visited = {getattr(node, "id", None) for node in nodes}
        for node in nodes:
            node_id = getattr(node, "id", None)
            node_type = getattr(node, "node_type", None)
            if not isinstance(node_id, str) or not isinstance(node_type, NodeType):
                continue
            if node_type not in {
                NodeType.IDEA, NodeType.ASSET, NodeType.PERSON, NodeType.CLAIM,
                NodeType.SOURCE_REVISION, NodeType.RELATION_ASSERTION,
            }:
                continue
            rows = self._rows(_SUPERSEDER_ROWS, (self.owner_id, node_type.value, node_id))
            if len(rows) > 2:
                raise GraphWriteError("relation endpoint has an ambiguous successor family")
            for row in rows:
                element_id, envelope, properties = _record_from_row(row)
                successor_id = properties.get("id")
                if not isinstance(successor_id, str) or successor_id in visited:
                    continue
                successor = self.get_node(successor_id)
                if successor is None or successor.owner_id != self.owner_id:
                    raise GraphWriteError("relation endpoint successor is invalid")
                visited.add(successor_id)
                if successor.id not in engine._nodes:
                    engine._nodes[successor.id] = successor
                    engine._node_history[successor.id] = [successor]

    def _seed_evidence_edges(
        self,
        engine: InMemoryGraphWriteService,
        evidence_ids: tuple[str, ...],
    ) -> None:
        for evidence_id in evidence_ids:
            evidence = engine._nodes.get(evidence_id)
            chunk_id = getattr(evidence, "content_chunk_id", None)
            if not isinstance(chunk_id, str):
                continue
            self._cursor.execute(_EVIDENCE_EDGE_ROWS, (
                self.owner_id, self.owner_id, self.owner_id, evidence_id, chunk_id,
            ))
            rows = tuple(_row_mapping(self._cursor, row) for row in self._cursor.fetchall())
            if len(rows) > 4:
                raise GraphWriteError("Evidence structural references exceed their bound")
            engine._structural_edges.extend(
                (row.get("source_id"), row.get("edge_type"), row.get("target_id"))
                for row in rows
                if all(isinstance(row.get(key), str) for key in ("source_id", "edge_type", "target_id"))
            )

    def _relationship_records(
        self,
        assertion: RelationAssertion,
        assertion_element_id: str,
    ) -> tuple[dict[str, Any], ...]:
        try:
            edges = relation_assertion_structural_edges(assertion)
        except Exception:
            raise GraphWriteError("RelationAssertion structural references are invalid") from None
        result: list[dict[str, Any]] = []
        for source_id, edge_type, target_id in edges:
            if source_id != assertion.id:
                raise GraphWriteError("RelationAssertion structural edge source is invalid")
            endpoint_id = self._node_element_id(target_id)
            edge_id = _runtime_element_id(
                "relationship", self.owner_id, f"{edge_type}:{assertion.id}:{target_id}",
            )
            result.append({
                "element_id": edge_id,
                "record_type": "relationship",
                "type": edge_type,
                "start_node_element_id": assertion_element_id,
                "end_node_element_id": endpoint_id,
                "properties": {"id": edge_id, "owner_id": self.owner_id},
            })
        return tuple(result)

    def _node_element_id(self, node_id: str) -> str:
        self._cursor.execute(_NODE_ELEMENT, (self.owner_id, node_id))
        rows = self._cursor.fetchall()
        if len(rows) != 1:
            raise GraphWriteError("RelationAssertion structural endpoint is missing or ambiguous")
        element_id = _value(rows[0], 0, "element_id")
        if not isinstance(element_id, str) or not element_id:
            raise GraphWriteError("RelationAssertion structural endpoint is invalid")
        return element_id

    def _endpoint_reference(
        self,
        node_type: NodeType,
        properties: Mapping[str, Any],
        raw_labels: Any,
    ) -> PersistedNodeReference:
        labels = {
            NodeType.OWNER_PROFILE: "OwnerProfile",
            NodeType.PERSON: "Person",
            NodeType.ORGANIZATION: "Organization",
            NodeType.RESEARCH_CAMPAIGN: "ResearchCampaign",
            NodeType.FACET: "Facet",
            NodeType.EXPERIMENT: "Experiment",
            NodeType.INSTRUCTION_ARTIFACT: "InstructionArtifact",
            NodeType.ENTITY_REVISION: "EntityRevision",
            NodeType.REPORT_VERSION: "ReportVersion",
            NodeType.RESEARCH_RUN: "ResearchRun",
            NodeType.RESEARCH_MATERIAL: "ResearchMaterial",
        }
        expected_label = labels.get(node_type)
        identity, owner = properties.get("id"), properties.get("owner_id")
        raw_revision = properties.get("revision", 0)
        payload = _json_object(properties.get("payload_json"))
        if (
            expected_label is None
            or not isinstance(identity, str) or not identity
            or owner != self.owner_id or payload.get("id") != identity
            or payload.get("owner_id") != self.owner_id
            or type(raw_revision) is not int or raw_revision < 0
            or not isinstance(raw_labels, (list, tuple))
            or set(raw_labels) not in ({expected_label}, {expected_label, "FounderGraphSearchable"})
        ):
            raise GraphWriteError("persisted relation endpoint payload is invalid")
        try:
            raw_status = payload.get("status", properties.get("status", Status.ACTIVE.value))
            status = raw_status if isinstance(raw_status, Status) else Status(raw_status)
            raw_egress = payload.get("egress_policy", properties.get("egress_policy", EgressPolicy.LOCAL_ONLY.value))
            egress = raw_egress if isinstance(raw_egress, EgressPolicy) else EgressPolicy(raw_egress)
        except (TypeError, ValueError):
            raise GraphWriteError("persisted relation endpoint policy is invalid") from None
        property_status = properties.get("status")
        property_egress = properties.get("egress_policy")
        if property_status is not None and property_status != status.value:
            raise GraphWriteError("persisted relation endpoint status differs")
        if property_egress is not None and property_egress != egress.value:
            raise GraphWriteError("persisted relation endpoint policy differs")
        payload_revision = payload.get("revision", payload.get("aggregate_revision", raw_revision))
        property_predecessor = properties.get("supersedes_id")
        payload_predecessor = payload.get("supersedes_id")
        if (
            type(payload_revision) is not int or payload_revision != raw_revision
            or property_predecessor is not None and property_predecessor != payload_predecessor
        ):
            raise GraphWriteError("persisted relation endpoint revision differs")
        return _RelationEndpointReference(
            id=identity,
            owner_id=self.owner_id,
            node_type=node_type,
            revision=raw_revision,
            fields=payload,
            status=status,
            egress_policy=egress,
            supersedes_id=payload.get("supersedes_id"),
        )

    def _prior_receipt(self, key: str) -> tuple[str, WriteReceipt] | None:
        self._cursor.execute(_SELECT_RECEIPT, (self.owner_id, key))
        receipt_rows = self._cursor.fetchall()
        if len(receipt_rows) > 1:
            raise GraphWriteError("persisted RelationAssertion receipt is ambiguous")
        runtime: tuple[str, WriteReceipt] | None = None
        if receipt_rows:
            row = receipt_rows[0]
            operation = _value(row, 0, "operation")
            fingerprint = _value(row, 1, "fingerprint")
            receipt = _decode_receipt(_value(row, 2, "receipt"), key=key)
            if operation != receipt.operation or not isinstance(fingerprint, str) or len(fingerprint) != 64:
                raise GraphWriteError("persisted RelationAssertion receipt is invalid")
            runtime = fingerprint, receipt
        self._cursor.execute(_SELECT_AUDIT, (self.owner_id, key))
        audit_rows = self._cursor.fetchall()
        if len(audit_rows) > 1:
            raise GraphWriteError("persisted RelationAssertion audit is ambiguous")
        audit = None
        if audit_rows:
            audit = _audit_receipt(_value(audit_rows[0], 1, "record"), owner_id=self.owner_id, key=key)
        if runtime and audit and (
            runtime[0] != audit[0] or _receipt_json(runtime[1]) != _receipt_json(audit[1])
        ):
            raise GraphWriteError("RelationAssertion receipt and audit do not agree")
        return runtime or audit

    def _rows(self, sql: str, params: Any) -> tuple[Mapping[str, Any], ...]:
        self._cursor.execute(sql, params)
        return tuple(_row_mapping(self._cursor, row) for row in self._cursor.fetchall())

    def _rollback_savepoint(self, savepoint: str) -> None:
        try:
            self._cursor.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
        except Exception:
            raise GraphWriteError("RelationAssertion transaction could not be safely rolled back") from None


__all__ = ["PostgresRelationWriteService"]
