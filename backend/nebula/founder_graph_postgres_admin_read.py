"""Owner-scoped full inventory and canonical relation reads for graph admin."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timezone
from enum import Enum
import json
from time import monotonic
from typing import Any

from .founder_graph import (
    EgressPolicy,
    Idea,
    NodeType,
)
from .founder_graph_errors import DomainValidationError
from .founder_graph_neo4j import Neo4jGraphGateway
from .founder_graph_neo4j_idea_brief import _decode_persisted_idea_brief
from .founder_graph_neo4j_read import parse_node_payload
from .founder_graph_postgres_brief_read import PostgresGraphBriefReadService
from .founder_graph_postgres_mcp_read import (
    _FAMILY_NODE_TYPES,
    _MAX_FAMILY_DEPTH,
    _MAX_FAMILY_ROWS,
    PostgresGraphReadPort,
)
from .founder_graph_postgres_search import _decode_node, _node_row, _record
from .founder_graph_source_decode import _EMBEDDING_PROPERTY_KINDS, _validate_embedding_properties
from .founder_graph_read import (
    GraphReadError,
    GraphReadNotFoundError,
    GraphReadService,
    GraphReadUnavailableError,
    RelationPathStep,
)
from .founder_graph_lifecycle_resolver import resolve_restored_idea_reference
from .founder_graph_read_contract import FIELD_ALLOWLIST, NON_CURRENT_STATUSES
from .founder_graph_write import GraphReadSnapshot


_PAGE_SIZE = 1000


def _valid_embedding_vector_sql(vector_name: str, dimensions_name: str) -> str:
    properties = "n.record->'properties'"
    vector = f"{properties}->'{vector_name}'"
    dimensions = f"{properties}->'{dimensions_name}'"
    return f"""CASE
        WHEN NOT ({properties} ? '{vector_name}') THEN TRUE
        WHEN jsonb_typeof({vector}) <> 'array' THEN FALSE
        WHEN EXISTS (
            SELECT 1
            FROM jsonb_array_elements({vector}) AS component(value)
            WHERE CASE WHEN jsonb_typeof(component.value) = 'number'
                THEN abs(component.value::text::numeric) <= 1.7976931348623157e308::numeric
                ELSE FALSE END IS NOT TRUE
        ) THEN FALSE
        WHEN jsonb_array_length({vector}) = 0 THEN TRUE
        WHEN NOT ({properties} ? '{dimensions_name}') THEN TRUE
        WHEN jsonb_typeof({dimensions}) <> 'number' THEN FALSE
        WHEN ({dimensions})::text !~ '^[1-9][0-9]*$' THEN FALSE
        ELSE ({dimensions})::text = jsonb_array_length({vector})::text
    END"""


_VALID_EMBEDDINGS = (
    f"({_valid_embedding_vector_sql('search_embedding', 'embedding_dimensions')})"
    " AND "
    f"({_valid_embedding_vector_sql('search_embedding_e5base', 'embedding_e5base_dimensions')})"
)
_NODE_PAGE = f"""SELECT n.element_id,
       (CASE
          WHEN n.record->'properties'->>'node_type' IS NULL
            AND NOT (n.record->'labels' @> '["IdeaBriefVersion"]'::jsonb)
            AND NOT (n.record->'labels' @> '["FounderGraphAssertionFamilyLock"]'::jsonb)
            AND NOT (n.record->'labels' @> '["FounderGraphJobQueueLock"]'::jsonb)
          THEN jsonb_build_object(
              'element_id', n.record->'element_id',
              'record_type', n.record->'record_type',
              'labels', n.record->'labels',
              'properties', jsonb_build_object(
                  'owner_id', n.record->'properties'->'owner_id',
                  'id', n.record->'properties'->'id'
              )
          )
          WHEN n.record->'properties'->>'status' IN
               ('retracted','superseded','expired','cancelled','revoked','archived')
            OR n.record->'properties'->>'node_type' IN ('source','source_revision','content_chunk')
          THEN CASE WHEN {_VALID_EMBEDDINGS} THEN
              n.record #- '{{properties,search_embedding}}'
                        #- '{{properties,search_embedding_e5base}}'
              ELSE n.record
          END
          ELSE n.record #- '{{properties,search_embedding}}'
                     #- '{{properties,search_embedding_e5base}}'
        END)::text AS record
FROM nebula_graph.read_nodes n
WHERE n.record->'properties'->>'owner_id'=%(owner_id)s
  AND n.element_id>%(after)s
ORDER BY n.element_id
LIMIT %(limit)s"""
_EDGE_PAGE = """SELECT r.element_id AS edge_element_id,
       r.source_element_id,r.target_element_id,r.record::text AS edge_record,
       s.record->'properties'->>'id' AS source_id,
       s.record->'properties'->>'owner_id' AS source_owner_id,
       t.record->'properties'->>'id' AS target_id,
       t.record->'properties'->>'owner_id' AS target_owner_id
FROM nebula_graph.read_relationships r
JOIN nebula_graph.read_nodes s ON s.element_id=r.source_element_id
JOIN nebula_graph.read_nodes t ON t.element_id=r.target_element_id
WHERE s.record->'properties'->>'owner_id'=%(owner_id)s
  AND t.record->'properties'->>'owner_id'=%(owner_id)s
  AND (r.record->'properties'->>'owner_id' IS NULL
       OR r.record->'properties'->>'owner_id'=%(owner_id)s)
  AND r.element_id>%(after)s
ORDER BY r.element_id
LIMIT %(limit)s"""


class _SnapshotReadPort:
    """The small snapshot contract GraphReadService needs for one assertion."""

    def __init__(self, owner_id: str) -> None:
        self.owner_id = owner_id
        self.snapshot: GraphReadSnapshot | None = None

    def read_snapshot(self) -> GraphReadSnapshot:
        if self.snapshot is None:
            raise GraphReadUnavailableError("admin graph snapshot is unavailable")
        return self.snapshot


def _decode_record(raw: Any, *, expected_type: str, element_id: Any) -> Mapping[str, Any]:
    try:
        record = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        raise GraphReadNotFoundError("admin graph record was not found") from None
    expected_keys = (
        {"element_id", "record_type", "labels", "properties"}
        if expected_type == "node"
        else {"element_id", "record_type", "type", "start_node_element_id", "end_node_element_id", "properties"}
    )
    if (
        not isinstance(record, Mapping)
        or set(record) != expected_keys
        or record.get("record_type") != expected_type
        or record.get("element_id") != element_id
        or not isinstance(record.get("properties"), Mapping)
    ):
        raise GraphReadNotFoundError("admin graph record was not found")
    return record


def _is_owner_system_lock(labels: list[str], properties: Mapping[str, Any], owner_id: str) -> bool:
    """Recognize only the two owner-scoped internal lock records without node IDs."""
    if labels == ["FounderGraphAssertionFamilyLock"]:
        return (
            set(properties) == {"owner_id", "family_key"}
            and properties.get("owner_id") == owner_id
            and type(properties.get("family_key")) is str
            and bool(properties["family_key"])
        )
    if labels == ["FounderGraphJobQueueLock"]:
        return (
            set(properties) == {"owner_id", "version"}
            and properties.get("owner_id") == owner_id
            and type(properties.get("version")) is int
            and properties["version"] >= 0
        )
    return False


class _CanonicalNodeDecodeError(Exception):
    """A validated stored record cannot be represented as its current node type."""


def _brief_from_record(record: Mapping[str, Any], owner_id: str):
    properties = record["properties"]
    labels = record["labels"]
    if (
        not isinstance(labels, list)
        or len(labels) != len(set(labels))
        or set(labels) not in ({"IdeaBriefVersion"}, {"IdeaBriefVersion", "FounderGraphSearchable"})
        or properties.get("node_type") not in (None, "idea_brief_version")
    ):
        raise GraphReadNotFoundError("admin graph record was not found")
    try:
        return _decode_persisted_idea_brief({
            "id": properties.get("id"),
            "owner_id": properties.get("owner_id"),
            "node_type": properties.get("node_type"),
            "revision": properties.get("revision"),
            "idea_lineage_root_id": properties.get("idea_lineage_root_id"),
            "supersedes_id": properties.get("supersedes_id"),
            "payload_json": properties.get("payload_json"),
        }, owner_id=owner_id, legacy_label_checked=True)
    except Exception:
        raise GraphReadNotFoundError("admin graph record was not found") from None


def _decode_hidden_node(record: Any, *, owner_id: str, raw_status: str) -> Any:
    """Use the existing strict decoder while retaining hidden history status."""
    envelope = dict(record.envelope)
    properties = dict(record.properties)
    payload = parse_node_payload(_node_row(record))
    if payload.get("status") != raw_status or properties.get("status") != raw_status:
        raise GraphReadNotFoundError("admin graph record was not found")
    kind = properties.get("node_type")
    try:
        node_type = NodeType(kind)
        original_search_text = _search_text(node_type, payload)
        if properties.get("search_text") != original_search_text:
            raise ValueError("persisted search projection differs")
        # Validate every stored embedding field against the untouched status
        # and canonical search projection before building a temporary active
        # record for the current-node decoder.
        _validate_embedding_properties(properties, original_search_text)
    except Exception:
        raise GraphReadNotFoundError("admin graph record was not found") from None
    temporary_status = "inferred" if kind == NodeType.RELATION_ASSERTION.value else "active"
    payload["status"] = temporary_status
    properties["status"] = temporary_status
    properties["search_text"] = _search_text(node_type, payload)
    for name in _EMBEDDING_PROPERTY_KINDS:
        properties.pop(name, None)
    properties["payload_json"] = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )
    envelope["properties"] = properties
    adjusted = _record(envelope, expected_type="node", element_id=record.element_id)
    try:
        node, _view = _decode_node(adjusted, owner_id)
    except GraphReadError as error:
        if type(error) is not GraphReadError and not isinstance(error, GraphReadNotFoundError):
            raise
        raise _CanonicalNodeDecodeError from None
    except (DomainValidationError, TypeError, ValueError, KeyError):
        raise _CanonicalNodeDecodeError from None
    status_value = getattr(node, "status", None)
    try:
        original_status = type(status_value)(raw_status) if isinstance(status_value, Enum) else raw_status
        return replace(node, status=original_status)
    except (TypeError, ValueError):
        raise _CanonicalNodeDecodeError from None


def _search_text(node_type: NodeType, payload: Mapping[str, Any]) -> str:
    searchable_fields = FIELD_ALLOWLIST[node_type]
    return " ".join(str(payload[name]) for name in searchable_fields if name in payload)[:16_000]


class PostgresGraphAdminReadPort:
    """Complete owner inventory plus the existing shareable read projections.

    The caller supplies a callback bound to one existing transaction cursor. A
    read-only audit can use REPEATABLE READ; a write composition can use its
    READ COMMITTED cursor after taking the owner lock. This port never opens,
    commits, or retains a database connection. Inventory pages are keyed by
    element identity and remain internal to the request.
    """

    def __init__(
        self,
        fetch_rows: Callable[[str, Mapping[str, Any]], Sequence[Mapping[str, Any]]],
        *,
        owner_id: str,
        transaction_cursor: Any | None = None,
    ) -> None:
        if not callable(fetch_rows):
            raise TypeError("fetch_rows must be callable")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id is required")
        self._fetch_rows = fetch_rows
        self._owner_id = owner_id.strip()
        self.transaction_cursor = transaction_cursor
        self._fetcher = PostgresGraphReadPort(fetch_rows, owner_id=self._owner_id)
        self._brief_reader = PostgresGraphBriefReadService(fetch_rows, owner_id=self._owner_id)
        self._snapshot_port = _SnapshotReadPort(self._owner_id)
        self._graph_reads = GraphReadService(self._snapshot_port)
        self._cache: tuple[dict[str, dict[str, Any]], tuple[tuple[str, str, str], ...], tuple[Any, ...]] | None = None
        self._nonshareable_edges: set[tuple[str, str, str]] = set()
        self._raw_only_node_ids: set[str] = set()
        self._assertion_index: dict[str, RelationPathStep] | None = None
        self._shareable_idea_brief_ids: dict[str, str] | None = None
        self._family_rows_by_id: dict[str, dict[str, Any]] = {}
        self._family_children: dict[tuple[str, str], list[dict[str, Any]]] = {}

    @property
    def owner_id(self) -> str:
        return self._owner_id

    def invalidate(self) -> None:
        """Drop request-local inventory after a same-transaction cleanup write."""
        self._cache = None
        self._nonshareable_edges.clear()
        self._raw_only_node_ids.clear()
        self._snapshot_port.snapshot = None
        self._assertion_index = None
        self._shareable_idea_brief_ids = None
        self._family_rows_by_id.clear()
        self._family_children.clear()

    def nonshareable_edges(self) -> frozenset[tuple[str, str, str]]:
        """Keep all references in the local deletion guard, even restricted ones."""
        self._load_inventory()
        return frozenset(self._nonshareable_edges)

    def inventory(self) -> tuple[dict[str, dict[str, Any]], tuple[tuple[str, str, str], ...]]:
        payloads, edges, _legacy = self._load_inventory()
        return payloads, edges

    def legacy_relations(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self._load_inventory()[2]]

    def fetch(self, node_id: str, *, owner_id: str):
        if not isinstance(owner_id, str) or not owner_id.strip() or owner_id.strip() != self._owner_id:
            return self._fetcher.fetch(node_id, owner_id=owner_id)
        if not isinstance(node_id, str) or not node_id.strip() or len(node_id) > 200:
            return self._fetcher.fetch(node_id, owner_id=owner_id)
        self._load_inventory()
        if node_id.strip() in self._raw_only_node_ids:
            raise GraphReadNotFoundError("node was not found")
        return self._fetcher.fetch(node_id, owner_id=owner_id)

    def fetch_many(self, node_ids: Sequence[str], *, owner_id: str) -> dict[str, Any]:
        """Use the strict canonical decoder over this inventory's family snapshot."""
        if owner_id != self._owner_id:
            return self._fetcher.fetch_many(node_ids, owner_id=owner_id)
        if (
            not isinstance(node_ids, Sequence) or isinstance(node_ids, (str, bytes))
            or len(node_ids) > 50
            or any(not isinstance(identity, str) or not identity.strip() or len(identity) > 200
                   for identity in node_ids)
        ):
            return self._fetcher.fetch_many(node_ids, owner_id=owner_id)
        self._load_inventory()
        payloads = self._cache[0] if self._cache is not None else {}
        family_ids, direct_ids = [], []
        for identity in dict.fromkeys(node_id.strip() for node_id in node_ids):
            if identity in self._raw_only_node_ids:
                continue
            payload = payloads.get(identity)
            if payload is None:
                continue
            if payload.get("node_type") in _FAMILY_NODE_TYPES:
                family_ids.append(identity)
            else:
                direct_ids.append(identity)

        views: dict[str, Any] = {}
        for identity in family_ids:
            try:
                views[identity] = self._fetcher._decode_family(
                    self._family_rows_for(identity), identity, owner_id,
                )
            except GraphReadNotFoundError:
                continue
        if direct_ids:
            views.update(self._fetcher.fetch_many(direct_ids, owner_id=owner_id))
        return views

    def _family_rows_for(self, node_id: str) -> tuple[dict[str, Any], ...]:
        """Rebuild the same bounded revision closure queried by the family SQL."""
        target = self._family_rows_by_id.get(node_id)
        if target is None:
            return ()
        rows: list[dict[str, Any]] = []
        pending: list[tuple[dict[str, Any], int, tuple[str, ...]]] = [
            (target, 0, (target["element_id"],)),
        ]
        while pending and len(rows) <= _MAX_FAMILY_ROWS:
            current, depth, path = pending.pop()
            rows.append({**current, "depth": depth})
            node_type = current.get("node_type")
            if depth >= _MAX_FAMILY_DEPTH or node_type not in _FAMILY_NODE_TYPES:
                continue
            neighbors = []
            parent_id = current.get("supersedes_id")
            parent = self._family_rows_by_id.get(parent_id) if isinstance(parent_id, str) else None
            if parent is not None and parent.get("node_type") == node_type:
                neighbors.append(parent)
            neighbors.extend(self._family_children.get((node_type, current["id"]), ()))
            for neighbor in neighbors:
                element_id = neighbor["element_id"]
                if element_id not in path:
                    pending.append((neighbor, depth + 1, (*path, element_id)))
        return tuple(rows)

    def fetch_idea_brief(self, idea_id: str, *, owner_id: str) -> dict[str, Any]:
        return self._brief_reader.fetch_idea_brief(idea_id, owner_id=owner_id)

    def fetch_idea_brief_ids(
        self, idea_ids: Sequence[str], *, owner_id: str,
    ) -> dict[str, str]:
        """Resolve current shareable brief IDs from the validated inventory snapshot."""
        if owner_id != self._owner_id or not isinstance(idea_ids, Sequence) or isinstance(idea_ids, (str, bytes)):
            return {}
        requested = {
            identity.strip() for identity in idea_ids
            if isinstance(identity, str) and identity.strip() and len(identity) <= 200
        }
        if not requested:
            return {}
        self._load_inventory()
        if self._shareable_idea_brief_ids is None:
            self._shareable_idea_brief_ids = self._build_shareable_idea_brief_ids()
        return {
            identity: self._shareable_idea_brief_ids[identity]
            for identity in requested if identity in self._shareable_idea_brief_ids
        }

    def _build_shareable_idea_brief_ids(self) -> dict[str, str]:
        snapshot = self._snapshot_port.snapshot
        if snapshot is None:
            return {}
        ideas = {
            node.id: node for node in snapshot.nodes
            if isinstance(node, Idea) and node.owner_id == self._owner_id
        }
        children: dict[str, list[Idea]] = {}
        for idea in ideas.values():
            if idea.supersedes_id is not None:
                children.setdefault(idea.supersedes_id, []).append(idea)
        latest_by_root = dict(snapshot.latest_idea_briefs)
        result: dict[str, str] = {}
        for root in ideas.values():
            if root.supersedes_id is not None:
                continue
            chain = [root]
            seen = {root.id}
            current = root
            while True:
                next_ideas = children.get(current.id, ())
                if len(next_ideas) > 1:
                    break
                if not next_ideas:
                    if (
                        GraphReadService._visible(current, self._owner_id)
                        and getattr(current.status, "value", current.status) != "failed"
                        and current.egress_policy is EgressPolicy.SHAREABLE
                    ):
                        latest = latest_by_root.get(root.id)
                        if (
                            latest is not None
                            and latest.owner_id == self._owner_id
                            and latest.idea_lineage_root_id == root.id
                            and latest.egress_policy == EgressPolicy.SHAREABLE.value
                            and resolve_restored_idea_reference(latest.based_on_idea_id, chain) is current
                        ):
                            result[current.id] = latest.id
                    break
                child = next_ideas[0]
                if child.id in seen or child.revision != current.revision + 1:
                    break
                chain.append(child)
                seen.add(child.id)
                current = child
        return result

    def fetch_relation_assertion(self, node_id: str, *, owner_id: str) -> RelationPathStep:
        if owner_id != self._owner_id:
            raise GraphReadNotFoundError("node was not found")
        self._load_inventory()
        if self._assertion_index is None:
            snapshot = self._snapshot_port.snapshot
            if snapshot is None:
                raise GraphReadUnavailableError("admin graph snapshot is unavailable")
            nodes = {node.id: node for node in snapshot.nodes}
            adjacency: dict[str, list[tuple[str, RelationPathStep]]] = {}
            GraphReadService._add_formal_assertion_edges(
                adjacency, snapshot, nodes, owner_id, datetime.now(timezone.utc), monotonic(), 30_000,
            )
            self._assertion_index = {
                step.relation_assertion_id: step
                for neighbors in adjacency.values()
                for _neighbor, step in neighbors
                if step.traversal_direction == "outgoing"
            }
        result = self._assertion_index.get(node_id)
        if result is None:
            raise GraphReadNotFoundError("node was not found")
        return result

    def _load_inventory(
        self,
    ) -> tuple[dict[str, dict[str, Any]], tuple[tuple[str, str, str], ...], tuple[Any, ...]]:
        if self._cache is not None:
            return self._cache

        payloads: dict[str, dict[str, Any]] = {}
        typed_nodes: dict[str, Any] = {}
        family_rows_by_id: dict[str, dict[str, Any]] = {}
        raw_only_node_ids: set[str] = set()
        briefs_by_root: dict[str, list[Any]] = {}
        element_to_identity: dict[str, str] = {}
        identity_to_element: dict[str, str] = {}
        after = ""
        while True:
            rows = self._rows(_NODE_PAGE, {
                "owner_id": self._owner_id, "after": after, "limit": _PAGE_SIZE,
            })
            if len(rows) > _PAGE_SIZE:
                raise GraphReadUnavailableError("Postgres admin inventory exceeded its page bound")
            previous = after
            for row in rows:
                element_id = row.get("element_id")
                record = _decode_record(row.get("record"), expected_type="node", element_id=element_id)
                properties = record["properties"]
                labels = record["labels"]
                if (
                    type(element_id) is not str or not element_id or element_id <= previous
                    or not isinstance(labels, list)
                    or any(type(label) is not str or not label for label in labels)
                    or len(labels) != len(set(labels))
                    or properties.get("owner_id") != self._owner_id
                ):
                    raise GraphReadNotFoundError("admin graph record was not found")
                previous = element_id

                system_lock_labels = {"FounderGraphAssertionFamilyLock", "FounderGraphJobQueueLock"}
                if any(label in system_lock_labels for label in labels):
                    if not _is_owner_system_lock(labels, properties, self._owner_id):
                        raise GraphReadNotFoundError("admin graph record was not found")
                    continue

                identity = properties.get("id")
                if type(identity) is not str or not identity or identity in identity_to_element:
                    raise GraphReadNotFoundError("admin graph record was not found")
                element_to_identity[element_id] = identity
                identity_to_element[identity] = element_id
                raw_kind = properties.get("node_type")
                if raw_kind in _FAMILY_NODE_TYPES:
                    raw_revision = properties.get("revision")
                    revision_text = "" if raw_revision is None else str(raw_revision)
                    family_rows_by_id[identity] = {
                        "element_id": element_id,
                        "labels": list(labels),
                        "id": identity,
                        "owner_id": self._owner_id,
                        "node_type": raw_kind,
                        "status": properties.get("status"),
                        "revision": (
                            int(revision_text)
                            if revision_text.isascii() and revision_text.isdigit() and len(revision_text) <= 9
                            else None
                        ),
                        "supersedes_id": properties.get("supersedes_id"),
                        "egress_policy": properties.get("egress_policy"),
                        "payload_json": properties.get("payload_json"),
                        "depth": 0,
                    }
                if raw_kind is None and "IdeaBriefVersion" not in labels:
                    continue
                kind = "idea_brief_version" if raw_kind is None else raw_kind
                if kind == "idea_brief_version":
                    brief = _brief_from_record(record, self._owner_id)
                    if brief.id != identity or brief.owner_id != self._owner_id:
                        raise GraphReadNotFoundError("admin graph record was not found")
                    payload = parse_node_payload({"payload_json": properties.get("payload_json")})
                    payloads[identity] = dict(payload, node_type=kind)
                    briefs_by_root.setdefault(brief.idea_lineage_root_id, []).append(brief)
                    continue
                try:
                    node_type = NodeType(kind)
                    label = Neo4jGraphGateway.label_for(node_type)
                except (TypeError, ValueError):
                    raise GraphReadNotFoundError("admin graph record was not found") from None
                if set(labels) not in ({label}, {label, "FounderGraphSearchable"}):
                    raise GraphReadNotFoundError("admin graph record was not found")
                decoded_record = _record(record, expected_type="node", element_id=element_id)
                row_values = _node_row(decoded_record)
                payload = parse_node_payload(row_values)
                if (
                    payload.get("owner_id") != self._owner_id
                    or payload.get("id") != identity
                    or payload.get("status") != properties.get("status")
                    or payload.get("egress_policy") != properties.get("egress_policy")
                ):
                    raise GraphReadNotFoundError("admin graph record was not found")
                if kind != node_type.value:
                    raise GraphReadNotFoundError("admin graph record was not found")
                node = None
                try:
                    node, _view = _decode_node(decoded_record, self._owner_id)
                except GraphReadNotFoundError:
                    status = properties.get("status")
                    if isinstance(status, str) and status in NON_CURRENT_STATUSES:
                        try:
                            node = _decode_hidden_node(
                                decoded_record, owner_id=self._owner_id, raw_status=status,
                            )
                        except _CanonicalNodeDecodeError:
                            node = None
                except (DomainValidationError, TypeError, ValueError, KeyError):
                    node = None
                except GraphReadError as error:
                    # Decode-time base errors indicate malformed canonical fields;
                    # operational read subclasses must still escape to the caller.
                    if type(error) is not GraphReadError:
                        raise
                    node = None
                if node is None:
                    payloads[identity] = dict(payload, node_type=kind)
                    raw_only_node_ids.add(identity)
                    continue
                if getattr(node, "id", None) != identity or getattr(node, "owner_id", None) != self._owner_id:
                    raise GraphReadNotFoundError("admin graph record was not found")
                payloads[identity] = dict(payload, node_type=kind)
                typed_nodes[identity] = node
            if not rows:
                break
            after = previous

        for root_id, history in briefs_by_root.items():
            history.sort(key=lambda brief: (brief.revision, brief.id))
            if len({item.id for item in history}) != len(history):
                raise GraphReadNotFoundError("admin graph record was not found")
            Neo4jGraphGateway._validate_idea_brief_chain(tuple(history), root_id)

        restricted = set()
        edges: list[tuple[str, str, str]] = []
        edge_ids: set[str] = set()
        legacy: list[dict[str, Any]] = []
        after = ""
        while True:
            rows = self._rows(_EDGE_PAGE, {
                "owner_id": self._owner_id, "after": after, "limit": _PAGE_SIZE,
            })
            if len(rows) > _PAGE_SIZE:
                raise GraphReadUnavailableError("Postgres admin inventory exceeded its page bound")
            previous = after
            for row in rows:
                edge_id = row.get("edge_element_id")
                if type(edge_id) is not str or not edge_id or edge_id <= previous or edge_id in edge_ids:
                    raise GraphReadNotFoundError("admin graph record was not found")
                previous = edge_id
                edge = _decode_record(row.get("edge_record"), expected_type="relationship", element_id=edge_id)
                properties = edge["properties"]
                relation_owner = properties.get("owner_id")
                if relation_owner not in (None, self._owner_id):
                    continue
                source_element = row.get("source_element_id")
                target_element = row.get("target_element_id")
                source_id = element_to_identity.get(source_element)
                target_id = element_to_identity.get(target_element)
                if (
                    edge.get("start_node_element_id") != source_element
                    or edge.get("end_node_element_id") != target_element
                    or source_id is None
                    or target_id is None
                    or row.get("source_id") != source_id
                    or row.get("target_id") != target_id
                    or row.get("source_owner_id") != self._owner_id
                    or row.get("target_owner_id") != self._owner_id
                    or not isinstance(edge.get("type"), str) or not edge["type"]
                ):
                    raise GraphReadNotFoundError("admin graph record was not found")
                edge_ids.add(edge_id)
                relation = edge["type"]
                edges.append((source_id, relation, target_id))
                if properties.get("egress_policy", "shareable") != "shareable":
                    restricted.add((source_id, relation, target_id))
                if properties.get("status") is not None:
                    legacy.append(self._legacy_relation(edge, source_id, target_id))
            if not rows:
                break
            after = previous

        latest_briefs = tuple(
            (root_id, max(history, key=lambda brief: (brief.revision, brief.id)))
            for root_id, history in sorted(briefs_by_root.items()) if history
        )
        self._snapshot_port.snapshot = GraphReadSnapshot(
            nodes=tuple(typed_nodes.values()), relations=(), structural_edges=tuple(edges),
            idea_briefs=tuple(brief for history in briefs_by_root.values() for brief in history),
            latest_idea_briefs=latest_briefs,
        )
        self._raw_only_node_ids = raw_only_node_ids
        self._family_rows_by_id = family_rows_by_id
        family_children: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for row in family_rows_by_id.values():
            parent_id = row.get("supersedes_id")
            if isinstance(parent_id, str):
                family_children.setdefault((row["node_type"], parent_id), []).append(row)
        self._family_children = family_children
        self._nonshareable_edges = restricted
        self._cache = payloads, tuple(edges), tuple(legacy)
        return self._cache

    @staticmethod
    def _legacy_relation(edge: Mapping[str, Any], source_id: str, target_id: str) -> dict[str, Any]:
        properties = edge["properties"]
        relation = edge.get("type")
        status = properties.get("status")
        evidence = properties.get("evidence_ids_json", "[]")
        if isinstance(evidence, str):
            try:
                evidence = json.loads(evidence)
            except (TypeError, ValueError):
                raise GraphReadNotFoundError("admin graph record was not found") from None
        if (
            not isinstance(relation, str) or not relation
            or not isinstance(status, str)
            or not isinstance(evidence, (list, tuple))
            or any(type(identity) is not str or not identity for identity in evidence)
        ):
            raise GraphReadNotFoundError("admin graph record was not found")
        expiry = properties.get("expires_at")
        if expiry is not None:
            if not isinstance(expiry, str):
                raise GraphReadNotFoundError("admin graph record was not found")
            try:
                parsed = datetime.fromisoformat(expiry.replace("Z", "+00:00"))
            except ValueError:
                raise GraphReadNotFoundError("admin graph record was not found") from None
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise GraphReadNotFoundError("admin graph record was not found")
        return {
            "id": edge.get("element_id"), "source_id": source_id, "target_id": target_id,
            "relation": relation, "status": status, "expires_at": expiry,
            "evidence_ids": list(evidence),
        }

    def _rows(self, sql: str, params: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
        try:
            rows = tuple(self._fetch_rows(sql, params))
        except Exception:
            raise GraphReadUnavailableError("Postgres admin read is unavailable") from None
        if any(not isinstance(row, Mapping) for row in rows):
            raise GraphReadUnavailableError("Postgres admin read returned invalid rows")
        return rows


__all__ = ["PostgresGraphAdminReadPort"]
