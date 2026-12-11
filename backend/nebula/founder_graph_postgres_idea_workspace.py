"""Bounded typed workspace loading for owner-scoped Idea commands."""
from __future__ import annotations

from dataclasses import fields
import json
from collections.abc import Mapping
from typing import Any

from .founder_graph import (
    Claim,
    ClaimType,
    ContentChunk,
    EgressPolicy,
    Evidence,
    EvidencePolarity,
    Idea,
    NodeType,
    Source,
    SourceRevision,
    Status,
)
from .founder_graph_neo4j_codec import json_value, node_properties
from .founder_graph_neo4j_idea import decode_persisted_idea
from .founder_graph_neo4j_read import parse_node_payload
from .founder_graph_neo4j_run import _decode_provenance
from .founder_graph_postgres_mcp_read import (
    _FETCH_FAMILY,
    _MAX_FAMILY_DEPTH,
    _MAX_FAMILY_ROWS,
    PostgresGraphReadPort,
)
from .founder_graph_source_decode import (
    _EMBEDDING_PROPERTY_KINDS,
    _validate_embedding_properties,
    decode_source_chain_record,
)
from .founder_graph_write import GraphWriteError, InMemoryGraphWriteService
from .idea_brief import IdeaBriefVersion


_NODE_BY_ID = """SELECT element_id,record::text FROM nebula_graph.read_nodes
WHERE record->'properties'->>'owner_id'=%s
  AND record->'properties'->>'id'=%s ORDER BY element_id LIMIT 2"""
_MAX_CITATION_NODE_BYTES = 256 * 1024


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(_value: str) -> Any:
    raise ValueError("non-finite JSON")


def _json_object(raw: Any) -> dict[str, Any]:
    value = raw
    if isinstance(raw, str):
        if len(raw.encode("utf-8")) > _MAX_CITATION_NODE_BYTES:
            raise ValueError("record is too large")
        value = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if not isinstance(value, Mapping):
        raise ValueError("record is not an object")
    return dict(value)


def _json_list(raw: Any) -> list[Any]:
    value = raw
    if isinstance(raw, str):
        if len(raw.encode("utf-8")) > _MAX_CITATION_NODE_BYTES:
            raise ValueError("record is too large")
        value = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if not isinstance(value, list):
        raise ValueError("record labels are invalid")
    return value


def _row_mapping(cursor: Any, row: Any) -> Mapping[str, Any]:
    if isinstance(row, Mapping):
        return row
    description = getattr(cursor, "description", None)
    if not isinstance(description, (tuple, list)):
        raise GraphWriteError("Postgres row description is invalid")
    columns = [column[0] for column in description]
    if len(columns) != len(row):
        raise GraphWriteError("Postgres row shape is invalid")
    return dict(zip(columns, row))


def _record_from_row(row: Mapping[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    element_id = row.get("element_id")
    envelope = _json_object(row.get("record"))
    properties = _json_object(envelope.get("properties"))
    labels = envelope.get("labels")
    if (
        type(element_id) is not str or not element_id
        or envelope.get("element_id") != element_id
        or envelope.get("record_type") != "node"
        or not isinstance(labels, list)
        or any(type(label) is not str or not label for label in labels)
        or len(labels) != len(set(labels))
        or type(properties.get("owner_id")) is not str
        or type(properties.get("id")) is not str
    ):
        raise GraphWriteError("persisted node envelope is invalid")
    return element_id, envelope, properties


def _decode_typed_scalar_node(
    node_type: NodeType,
    properties: Mapping[str, Any],
    *,
    owner_id: str,
) -> Any:
    raw_payload = properties.get("payload_json")
    if not isinstance(raw_payload, str):
        raise GraphWriteError("persisted node payload is invalid")
    try:
        payload = _json_object(raw_payload)
        expected_fields = {item.name for item in fields(Claim if node_type is NodeType.CLAIM else Evidence)}
        if set(payload) != expected_fields:
            raise ValueError("payload fields differ")
        if payload.get("owner_id") != owner_id or payload.get("id") != properties.get("id"):
            raise ValueError("payload identity differs")
        values = dict(payload)
        values["provenance"] = _decode_provenance(values.get("provenance"))
        if node_type is NodeType.CLAIM:
            values["claim_type"] = ClaimType(values["claim_type"])
            values["classification"] = (
                ClaimType(values["classification"]) if values["classification"] is not None else None
            )
            values["status"] = Status(values["status"])
            values["egress_policy"] = EgressPolicy(values["egress_policy"])
            from .founder_graph_neo4j_run import _timestamp

            values["created_at"] = _timestamp(values["created_at"])
            value = Claim(**values)
        else:
            values["polarity"] = EvidencePolarity(values["polarity"])
            values["status"] = Status(values["status"])
            values["egress_policy"] = EgressPolicy(values["egress_policy"])
            value = Evidence(**values)
        canonical_payload = json_value(value)
        if canonical_payload != payload:
            raise ValueError("payload would change during hydration")
        expected_properties = node_properties(value)
        extras = set(properties) - set(expected_properties)
        if not extras.issubset(_EMBEDDING_PROPERTY_KINDS):
            raise ValueError("unknown typed property")
        if not set(expected_properties).issubset(properties):
            raise ValueError("typed property is missing")
        for name, expected in expected_properties.items():
            if name == "payload_json":
                if _json_object(properties[name]) != canonical_payload:
                    raise ValueError("typed payload differs")
            elif type(properties[name]) is not type(expected) or properties[name] != expected:
                raise ValueError("typed property differs")
        _validate_embedding_properties(
            {name: properties[name] for name in _EMBEDDING_PROPERTY_KINDS if name in properties},
            expected_properties["search_text"],
        )
        return value
    except GraphWriteError:
        raise
    except Exception:
        raise GraphWriteError("persisted typed node is invalid") from None


class PostgresIdeaCommandWorkspace:
    """Load only one Idea lineage and explicitly requested citation dependencies.

    The in-memory engine is a command workspace for validation, never storage.
    Its private maps are populated in one method so lifecycle and Brief writers
    can reuse the same bounded hydration rules.
    """

    def __init__(self, cursor: Any, owner_id: str) -> None:
        if not callable(getattr(cursor, "execute", None)) or not callable(getattr(cursor, "fetchall", None)):
            raise TypeError("a DB-API cursor is required")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id is required")
        self._cursor = cursor
        self.owner_id = owner_id.strip()
        self._write_ready = False
        self._loaded: dict[str, Any] = {}

    @property
    def loaded_nodes(self) -> tuple[Any, ...]:
        return tuple(self._loaded.values())

    def ensure_write_transaction(self) -> None:
        if self._write_ready:
            return
        try:
            self._cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                ("nebula-write:" + self.owner_id,),
            )
            self._cursor.execute("SELECT current_setting('transaction_isolation')")
            rows = self._cursor.fetchall()
            if len(rows) != 1 or str(rows[0][0]).lower() != "read committed":
                raise GraphWriteError("Idea writes require READ COMMITTED isolation")
        except GraphWriteError:
            raise
        except Exception:
            raise GraphWriteError("Idea write transaction could not be verified") from None
        self._write_ready = True

    def _rows(self, sql: str, params: Any) -> tuple[Mapping[str, Any], ...]:
        self._cursor.execute(sql, params)
        raw_rows = self._cursor.fetchall()
        return tuple(_row_mapping(self._cursor, row) for row in raw_rows)

    def load_idea_lineage(self, idea_id: str) -> tuple[Idea, ...]:
        if not isinstance(idea_id, str) or not idea_id.strip() or len(idea_id) > 200:
            raise GraphWriteError("Idea id is invalid")
        self.ensure_write_transaction()
        rows = self._rows(_FETCH_FAMILY, {
            "owner_id": self.owner_id,
            "node_id": idea_id.strip(),
            "max_depth": _MAX_FAMILY_DEPTH,
            "row_limit": _MAX_FAMILY_ROWS + 1,
        })
        if not rows or len(rows) > _MAX_FAMILY_ROWS:
            raise GraphWriteError("Idea lineage is missing or exceeds its bound")
        decoded: dict[str, Idea] = {}
        try:
            for row in rows:
                if row.get("node_type") != NodeType.IDEA.value:
                    raise ValueError("family contains a non-Idea")
                labels = _json_list(row.get("labels"))
                if set(labels) not in ({"Idea"}, {"Idea", "FounderGraphSearchable"}):
                    raise ValueError("Idea labels are invalid")
                payload = parse_node_payload(row)
                PostgresGraphReadPort._validate_row(row, payload, self.owner_id)
                if type(row.get("depth")) is not int or not 0 <= row["depth"] < _MAX_FAMILY_DEPTH:
                    raise ValueError("Idea lineage depth is invalid")
                idea_id_value = row.get("id")
                if not isinstance(idea_id_value, str) or idea_id_value in decoded:
                    raise ValueError("Idea lineage identity is ambiguous")
                value = decode_persisted_idea({
                    key: row.get(key)
                    for key in ("id", "owner_id", "node_type", "revision", "payload_json")
                }, owner_id=self.owner_id, expected_id=idea_id_value)
                if value.supersedes_id != row.get("supersedes_id"):
                    raise ValueError("Idea predecessor projection differs")
                decoded[idea_id_value] = value
        except Exception:
            raise GraphWriteError("persisted Idea lineage is invalid") from None
        if idea_id.strip() not in decoded:
            raise GraphWriteError("Idea lineage does not contain its requested node")
        self._loaded.update(decoded)
        return tuple(decoded.values())

    def get_node(self, node_id: str) -> Any | None:
        if not isinstance(node_id, str) or not node_id.strip() or len(node_id) > 200:
            raise GraphWriteError("node id is invalid")
        self.ensure_write_transaction()
        identity = node_id.strip()
        if identity in self._loaded:
            return self._loaded[identity]
        rows = self._rows(_NODE_BY_ID, (self.owner_id, identity))
        if len(rows) > 1:
            raise GraphWriteError("owner node identity is ambiguous")
        if not rows:
            return None
        try:
            element_id, envelope, properties = _record_from_row(rows[0])
            if properties.get("owner_id") != self.owner_id or properties.get("id") != identity:
                raise ValueError("node owner or id differs")
            labels = envelope["labels"]
            raw_type = properties.get("node_type")
            node_type = NodeType(raw_type)
            if node_type is NodeType.IDEA:
                self.load_idea_lineage(identity)
                return self._loaded.get(identity)
            if node_type in {NodeType.SOURCE, NodeType.SOURCE_REVISION, NodeType.CONTENT_CHUNK}:
                expected_label = {
                    NodeType.SOURCE: "Source",
                    NodeType.SOURCE_REVISION: "SourceRevision",
                    NodeType.CONTENT_CHUNK: "ContentChunk",
                }[node_type]
                if set(labels) not in ({expected_label}, {expected_label, "FounderGraphSearchable"}):
                    raise ValueError("source-chain label differs")
                value = decode_source_chain_record({"element_id": element_id, "record": envelope}, owner_id=self.owner_id)
            elif node_type in {NodeType.CLAIM, NodeType.EVIDENCE}:
                label = "Claim" if node_type is NodeType.CLAIM else "Evidence"
                if set(labels) not in ({label}, {label, "FounderGraphSearchable"}):
                    raise ValueError("citation label differs")
                value = _decode_typed_scalar_node(node_type, properties, owner_id=self.owner_id)
            else:
                return None
        except GraphWriteError:
            raise
        except Exception:
            raise GraphWriteError("persisted citation dependency is invalid") from None
        self._loaded[identity] = value
        return value

    def load_evidence_lineages(self, evidence_ids: tuple[str, ...]) -> tuple[Any, ...]:
        """Hydrate only the cited Evidence→Claim/Chunk→Revision→Source records."""
        pending = list(evidence_ids)
        visited: set[str] = set()
        while pending:
            identity = pending.pop()
            if identity in visited:
                continue
            visited.add(identity)
            node = self.get_node(identity)
            if isinstance(node, Evidence):
                pending.extend(
                    item for item in (node.claim_id, node.content_chunk_id, node.source_revision_id)
                    if isinstance(item, str) and item
                )
            elif isinstance(node, ContentChunk):
                pending.append(node.source_revision_id)
            elif isinstance(node, SourceRevision):
                pending.append(node.source_id)
            elif not isinstance(node, (Claim, Source)):
                raise GraphWriteError("cited Evidence lineage is incomplete")
        return self.loaded_nodes

    def seed_engine(
        self,
        engine: InMemoryGraphWriteService,
        *,
        idea_briefs: tuple[IdeaBriefVersion, ...] = (),
    ) -> None:
        if not isinstance(engine, InMemoryGraphWriteService) or engine.owner_id != self.owner_id:
            raise GraphWriteError("Idea command workspace owner does not match")
        # The only deliberate private-map access: seed a throwaway validator with
        # bounded current records; no state is retained after the DB transaction.
        for node in self._loaded.values():
            if getattr(node, "owner_id", None) != self.owner_id or not isinstance(getattr(node, "id", None), str):
                raise GraphWriteError("Idea command workspace contains an invalid node")
            engine._nodes[node.id] = node
            engine._node_history[node.id] = [node]
        for brief in idea_briefs:
            if not isinstance(brief, IdeaBriefVersion) or brief.owner_id != self.owner_id:
                raise GraphWriteError("Idea command workspace contains an invalid Brief")
            if brief.id in engine._idea_briefs:
                raise GraphWriteError("Idea command workspace contains duplicate Briefs")
            engine._idea_briefs[brief.id] = brief
            engine._idea_brief_ids_by_root.setdefault(brief.idea_lineage_root_id, []).append(brief.id)


__all__ = ["PostgresIdeaCommandWorkspace"]
