"""Bounded Postgres hybrid search with the shared Founder Graph expansion rules.

The caller owns each read-only repeatable-read transaction. Search preparation
and finalization are separate so an async Worker caller can await Cloudflare AI
between database transactions without holding a connection open.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
import json
import math
from typing import Any, Protocol

from .founder_graph import (
    Asset,
    Claim,
    ContentChunk,
    EgressPolicy,
    Evidence,
    Facet,
    Idea,
    NodeType,
    Provenance,
    RelationAssertion,
    RelationAssertionEdgeType,
    RelationType,
    Relationship,
    RelationshipStatus,
    Source,
    SourceRevision,
)
from .founder_graph_read_contract import NON_CURRENT_STATUSES
from .founder_graph_neo4j_read import (
    Neo4jGraphReadService,
    _INTERNAL_GRAPH_EDGES,
    _decode_assertion,
    node_view_from_row,
    parse_node_payload,
)
from .founder_graph_neo4j_run import _decode_provenance
from .founder_graph_neo4j_write import _hydrate_correction
from .founder_graph_postgres_brief_read import PostgresGraphBriefReadService
from .founder_graph_postgres_mcp_read import (
    PostgresGraphReadPort,
    _FETCH_FAMILY,
    _MAX_FAMILY_DEPTH,
    _MAX_FAMILY_ROWS,
    _NOT_FOUND,
)
from .founder_graph_mcp import McpReadSurface
from .founder_graph_read import (
    GraphReadError,
    GraphReadNotFoundError,
    GraphReadService,
    GraphReadSnapshot,
    GraphReadUnavailableError,
    NodeView,
    SearchHit,
    SearchPage,
    _node_view,
)
from .founder_graph_source_decode import decode_source_chain_record


_SEARCH_CANDIDATES = """
select * from nebula_graph.search_candidates(
  %(owner_id)s, %(query)s, %(embedding)s::nebula_search_extensions.vector
)
order by score desc, node_id
limit %(seed_limit)s
"""
_EXACT_TITLE_JOIN = "join nebula_graph.read_nodes current on current.element_id = d.element_id"
_EXACT_TITLE_CANDIDATES = """
with lexical_candidates as materialized (
  select d.owner_id, d.element_id, d.node_id, d.node_type, d.search_text,
         d.document_hash, d.egress_policy, d.is_current, d.deleted, d.model_id,
         1.0::double precision as score
  from nebula_graph.search_documents d
  where d.owner_id = %(owner_id)s
    and d.egress_policy = 'shareable'
    and d.is_current
    and not d.deleted
    and d.node_type <> 'relation_assertion'
    and d.model_id = '@cf/baai/bge-m3'
    and d.search_text operator(nebula_search_extensions.&@~) %(query)s
  order by nebula_search_extensions.pgroonga_score(d.tableoid, d.ctid) desc,
           d.node_id
  limit %(candidate_limit)s
), candidate_window as materialized (
  select count(*)::integer as lexical_candidate_count
  from lexical_candidates
), canonical_candidates as materialized (
  select d.*, current.record->'properties' as p,
         case
           when pg_input_is_valid(current.record->'properties'->>'payload_json', 'jsonb')
             then (current.record->'properties'->>'payload_json')::jsonb
           else '{}'::jsonb
         end as payload
  from lexical_candidates d
  """ + _EXACT_TITLE_JOIN + """
)
select node.owner_id, node.element_id, node.node_id, node.node_type, node.search_text,
       node.document_hash, node.egress_policy, node.is_current, node.deleted, node.model_id,
       node.score, candidate_window.lexical_candidate_count
from canonical_candidates node
cross join candidate_window
where node.owner_id = %(owner_id)s
  and node.egress_policy = 'shareable'
  and node.is_current
  and not node.deleted
  and node.node_type <> 'relation_assertion'
  and node.model_id = '@cf/baai/bge-m3'
  and node.p->>'owner_id' = %(owner_id)s
  and node.p->>'id' = node.node_id
  and node.p->>'node_type' = node.node_type
  and case node.node_type
        when 'idea' then coalesce(nullif(node.payload->>'title', ''), node.node_id)
        when 'asset' then coalesce(nullif(node.payload->>'name', ''), node.node_id)
        when 'person' then coalesce(nullif(node.payload->>'name', ''), node.node_id)
        when 'organization' then coalesce(nullif(node.payload->>'name', ''), node.node_id)
        when 'source' then coalesce(nullif(node.payload->>'title', ''), node.node_id)
        when 'research_material' then coalesce(nullif(node.payload->>'title', ''), node.node_id)
        when 'claim' then coalesce(nullif(node.payload->>'text', ''), node.node_id)
        when 'owner_profile' then coalesce(nullif(node.payload->>'display_name', ''), node.node_id)
        when 'research_campaign' then coalesce(nullif(node.payload->>'purpose', ''), node.node_id)
        when 'report_section' then coalesce(nullif(node.payload->>'title', ''), node.node_id)
        when 'decision' then coalesce(nullif(node.payload->>'text', ''), node.node_id)
        when 'experiment' then coalesce(nullif(node.payload->>'name', ''), node.node_id)
        else node.node_id
      end = %(title)s
order by node.node_id
limit 2
"""
_READ_NODE_ROWS = """
with target as materialized (
  select b.element_id, b.record->'properties'->>'id' as node_id
  from nebula_graph.base_nodes b
  where b.record->'properties'->>'owner_id' = %(owner_id)s
    and b.record->'properties'->>'id' = any(%(node_ids)s::text[])
  order by b.record->'properties'->>'id', b.element_id
  limit %(row_limit)s
)
select current.element_id, current.record
from target
join nebula_graph.read_nodes current on current.element_id = target.element_id
order by target.node_id, current.element_id
limit %(row_limit)s
"""
_READ_NODE_FAMILIES = """
with recursive current_family_nodes as materialized (
  select current.element_id,
         current.record->'properties'->>'owner_id' as owner_id,
         current.record->'properties'->>'id' as node_id,
         current.record->'properties'->>'node_type' as node_type,
         current.record->'properties'->>'supersedes_id' as supersedes_id
  from nebula_graph.base_nodes b
  join nebula_graph.read_nodes current on current.element_id = b.element_id
  where b.record->'properties'->>'owner_id' = %(owner_id)s
    and b.record->'properties'->>'node_type' in ('idea', 'asset', 'person')
), target as materialized (
  select distinct element_id
  from current_family_nodes
  where owner_id = %(owner_id)s
    and node_id = any(%(node_ids)s::text[])
    and node_type in ('idea', 'asset', 'person')
  order by element_id
  limit %(row_limit)s
), family(element_id) as (
  select element_id from target
  union
  select neighbor.element_id
  from family
  join current_family_nodes current on current.element_id = family.element_id
  join current_family_nodes neighbor
    on neighbor.owner_id = current.owner_id
   and neighbor.node_type = current.node_type
   and (neighbor.node_id = current.supersedes_id
        or neighbor.supersedes_id = current.node_id)
  where current.owner_id = %(owner_id)s
    and current.node_type in ('idea', 'asset', 'person')
), family_ids as materialized (
  select element_id from family limit %(row_limit)s
)
select current.element_id, current.record, 0 as depth
from family_ids
join nebula_graph.read_nodes current on current.element_id = family_ids.element_id
order by family_ids.element_id
limit %(row_limit)s
"""
_READ_ASSERTION_FAMILIES = """
select n.element_id, n.record
from nebula_graph.read_nodes n
where n.record->'properties'->>'owner_id' = %(owner_id)s
  and n.record->'properties'->>'node_type' = 'relation_assertion'
  and n.record->'properties'->>'assertion_family_id' = any(%(family_ids)s::text[])
order by n.record->'properties'->>'assertion_family_id',
         n.record->'properties'->>'revision', n.element_id
limit %(row_limit)s
"""
_READ_NEIGHBORHOOD_EDGES = """
with target_nodes as materialized (
  select distinct b.element_id
  from nebula_graph.base_nodes b
  where b.record->'properties'->>'owner_id' = %(owner_id)s
    and b.record->'properties'->>'id' = any(%(node_ids)s::text[])
), candidate_edge_ids as materialized (
  select edge.element_id
  from target_nodes selected
  join nebula_graph.read_relationships edge on edge.source_element_id = selected.element_id
  where edge.record->>'type' = any(%(edge_types)s::text[])
  union
  select edge.element_id
  from target_nodes selected
  join nebula_graph.read_relationships edge on edge.target_element_id = selected.element_id
  where edge.record->>'type' = any(%(edge_types)s::text[])
)
select edge.element_id as edge_element_id, edge.source_element_id,
       edge.target_element_id, edge.record as edge_record,
       source.record as source_record, target.record as target_record
from candidate_edge_ids candidate
join nebula_graph.read_relationships edge
  on edge.element_id = candidate.element_id
join nebula_graph.read_nodes source on source.element_id = edge.source_element_id
join nebula_graph.read_nodes target on target.element_id = edge.target_element_id
where source.record->'properties'->>'owner_id' = %(owner_id)s
  and target.record->'properties'->>'owner_id' = %(owner_id)s
  and edge.record->>'type' = any(%(edge_types)s::text[])
order by edge.element_id
limit %(row_limit)s
"""

_MAX_SEEDS = 50
_MAX_SNAPSHOT_NODES = 1_000
_MAX_SNAPSHOT_EDGES = 2_000
_MAX_RESULT_HITS = 500
_MAX_BRIEF_ROOTS = 50
_MAX_BRIEF_HISTORY_TOTAL = 1_000
_MAX_RELATION_ASSERTIONS = 500
_EXACT_TITLE_CANDIDATE_LIMIT = 50
# Both indexes still nominate up to 50. Bound the expensive two-hop proof
# expansion after rank fusion on the free cloud runtime.
_CANDIDATE_LIMIT = 8
_RERANK_LIMIT = 40
_EMBEDDING_MODEL = "@cf/baai/bge-m3"
_EMBEDDING_DIMENSIONS = 1024
_SEARCHABLE_EDGE_TYPES = frozenset(item.value for item in RelationType)
_ASSERTION_EDGE_TYPES = frozenset(item.value for item in RelationAssertionEdgeType)
_STRUCTURAL_EDGE_TYPES = _ASSERTION_EDGE_TYPES | _INTERNAL_GRAPH_EDGES
_FAMILY_NODE_TYPES = frozenset({NodeType.IDEA.value, NodeType.ASSET.value, NodeType.PERSON.value})


class SearchModels(Protocol):
    """Injected local/test model boundary; production callers can await externally."""

    def embed_query(self, text: str) -> Sequence[float]: ...

    def rerank(self, query: str, candidates: Sequence[str]) -> Sequence[float]: ...


@dataclass(frozen=True, slots=True)
class PreparedSearch:
    """A bounded search snapshot that can cross an async inference wait."""

    owner_id: str
    query: str
    embedding: tuple[float, ...]
    limit: int
    cursor: str | None
    candidate_rows: tuple[Mapping[str, Any], ...]
    page: SearchPage
    rerank_ids: tuple[str, ...]
    rerank_contexts: tuple[str, ...]
    context_hashes: Mapping[str, str]
    excluded_result_ids: tuple[str, ...] = ()
    expansion_seed_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _Record:
    element_id: str
    envelope: Mapping[str, Any]
    properties: Mapping[str, Any]

    @property
    def id(self) -> str:
        return str(self.properties.get("id", ""))

    @property
    def owner_id(self) -> str:
        return str(self.properties.get("owner_id", ""))

    @property
    def node_type(self) -> str:
        return str(self.properties.get("node_type", ""))


@dataclass(frozen=True, slots=True)
class _SnapshotNode:
    id: str
    owner_id: str
    node_type: NodeType
    status: str | None
    egress_policy: str | None
    supersedes_id: str | None = None


def public_search_text(view: NodeView) -> str:
    """Canonical search text derived only from the existing MCP field allowlist."""
    projection = McpReadSurface._project_view(view)
    if projection is None:
        raise GraphReadNotFoundError(_NOT_FOUND)
    fields = projection["fields"]
    if not isinstance(fields, Mapping):
        raise GraphReadNotFoundError(_NOT_FOUND)
    return " ".join(str(value) for value in fields.values() if value is not None).strip()


def public_search_hash(view: NodeView) -> str:
    return sha256(public_search_text(view).encode("utf-8")).hexdigest()


def _record(value: Any, *, expected_type: str, element_id: Any) -> _Record:
    envelope = value
    if isinstance(envelope, str):
        try:
            envelope = json.loads(envelope)
        except (TypeError, ValueError):
            raise GraphReadNotFoundError(_NOT_FOUND) from None
    if (
        not isinstance(envelope, Mapping)
        or envelope.get("record_type") != expected_type
        or envelope.get("element_id") != element_id
        or not isinstance(envelope.get("properties"), Mapping)
    ):
        raise GraphReadNotFoundError(_NOT_FOUND)
    labels = envelope.get("labels")
    if expected_type == "node" and not isinstance(labels, (list, tuple)):
        raise GraphReadNotFoundError(_NOT_FOUND)
    return _Record(str(element_id), envelope, envelope["properties"])


def _record_from_row(row: Mapping[str, Any]) -> _Record:
    return _record(row.get("record"), expected_type="node", element_id=row.get("element_id"))


def _validate_revision_family_depth(
    records: Sequence[_Record], seed_ids: Sequence[str], owner: str,
) -> None:
    """Preserve the family depth bound after SQL deduplicates reachable nodes."""
    by_id: dict[str, _Record] = {}
    for record in records:
        if record.owner_id != owner or not record.id or record.node_type not in _FAMILY_NODE_TYPES:
            raise GraphReadNotFoundError(_NOT_FOUND)
        prior = by_id.get(record.id)
        if prior is not None and (prior.element_id != record.element_id or prior.envelope != record.envelope):
            raise GraphReadNotFoundError(_NOT_FOUND)
        by_id[record.id] = record

    adjacency = {node_id: set() for node_id in by_id}
    for node_id, record in by_id.items():
        supersedes_id = record.properties.get("supersedes_id")
        if supersedes_id is None:
            continue
        if not isinstance(supersedes_id, str) or not supersedes_id:
            raise GraphReadNotFoundError(_NOT_FOUND)
        superseded = by_id.get(supersedes_id)
        if superseded is None or superseded.node_type != record.node_type:
            continue
        adjacency[node_id].add(supersedes_id)
        adjacency[supersedes_id].add(node_id)

    # A valid revision family is a forest. Reject malformed cycles before using
    # shortest paths to enforce the old per-seed depth bound.
    component_seen: set[str] = set()
    for start in adjacency:
        if start in component_seen:
            continue
        parents = {start: None}
        pending = deque((start,))
        component_seen.add(start)
        while pending:
            current_id = pending.popleft()
            for neighbor_id in adjacency[current_id]:
                if neighbor_id == parents[current_id]:
                    continue
                if neighbor_id in parents:
                    raise GraphReadNotFoundError(_NOT_FOUND)
                parents[neighbor_id] = current_id
                component_seen.add(neighbor_id)
                pending.append(neighbor_id)

    for seed_id in dict.fromkeys(seed_ids):
        if seed_id not in by_id:
            continue
        distances = {seed_id: 0}
        pending = deque((seed_id,))
        while pending:
            current_id = pending.popleft()
            next_depth = distances[current_id] + 1
            for neighbor_id in adjacency[current_id]:
                if neighbor_id in distances:
                    continue
                if next_depth >= _MAX_FAMILY_DEPTH:
                    raise GraphReadUnavailableError(
                        "Postgres graph search exceeded its revision-family bound"
                    )
                distances[neighbor_id] = next_depth
                pending.append(neighbor_id)


def _node_row(record: _Record) -> dict[str, Any]:
    p = record.properties
    return {
        "element_id": record.element_id,
        "id": p.get("id"),
        "owner_id": p.get("owner_id"),
        "node_type": p.get("node_type"),
        "status": p.get("status"),
        "revision": p.get("revision", 0),
        "supersedes_id": p.get("supersedes_id"),
        "egress_policy": p.get("egress_policy"),
        "payload_json": p.get("payload_json"),
        "record": record.envelope,
    }


def _decode_evidence(row: Mapping[str, Any], payload: Mapping[str, Any], owner: str) -> Evidence:
    from dataclasses import fields

    names = {item.name for item in fields(Evidence)}
    if not isinstance(payload, Mapping) or not set(payload).issubset(names) or names.difference(payload):
        raise GraphReadNotFoundError(_NOT_FOUND)
    values = dict(payload)
    provenance = values.get("provenance")
    if not isinstance(provenance, Mapping):
        raise GraphReadNotFoundError(_NOT_FOUND)
    values["provenance"] = _decode_provenance(provenance)
    try:
        evidence = Evidence(**values)
    except (TypeError, ValueError):
        raise GraphReadNotFoundError(_NOT_FOUND) from None
    if (
        evidence.id != row.get("id") or evidence.owner_id != owner
        or evidence.status.value != row.get("status")
        or evidence.egress_policy.value != row.get("egress_policy")
    ):
        raise GraphReadNotFoundError(_NOT_FOUND)
    return evidence


def _decode_facet(payload: Mapping[str, Any]) -> Facet:
    # The shared assertion validator requires an explicit typed share policy
    # at both endpoints. Never infer one from the surrounding relationship.
    values = dict(payload)
    try:
        normalized = values.pop("normalized_value")
        if not values.get("status") or not values.get("egress_policy"):
            raise GraphReadNotFoundError(_NOT_FOUND)
        values["created_at"] = datetime.fromisoformat(values["created_at"])
        values["provenance"] = _decode_provenance(values["provenance"])
        facet = Facet(**values)
    except (KeyError, TypeError, ValueError):
        raise GraphReadNotFoundError(_NOT_FOUND) from None
    if normalized != facet.normalized_value or facet.id != payload["id"] or facet.owner_id != payload["owner_id"]:
        raise GraphReadNotFoundError(_NOT_FOUND)
    return facet


def _decode_assertion_record(record: _Record, owner: str) -> RelationAssertion:
    row = _node_row(record)
    row.update({
        "assertion_id": row["id"],
        "assertion_owner_id": row["owner_id"],
        "assertion_node_type": row["node_type"],
        "assertion_status": row["status"],
        "assertion_revision": row["revision"],
        "assertion_egress_policy": row["egress_policy"],
        "assertion_payload_json": row["payload_json"],
    })
    return _decode_assertion(row, owner_id=owner)


def _decode_node(
    record: _Record, owner: str, *, allow_noncurrent_history: bool = False,
) -> tuple[Any, NodeView | None]:
    if record.owner_id != owner or not record.id:
        raise GraphReadNotFoundError(_NOT_FOUND)
    row = _node_row(record)
    payload = parse_node_payload(row)
    PostgresGraphReadPort._validate_row(row, payload, owner)
    try:
        # Hidden history is still needed to validate the current revision
        # endpoint. It has no public view or result id, but remains in the
        # canonical typed snapshot so omission cannot resurrect an old node.
        view = node_view_from_row(
            row, owner_id=owner, strict=not allow_noncurrent_history,
        )
    except GraphReadError:
        raise GraphReadNotFoundError(_NOT_FOUND) from None
    kind = view.node_type if view is not None else row.get("node_type")
    if kind == NodeType.IDEA.value:
        node = PostgresGraphReadPort._decode_revision(row, payload, owner)
    elif kind in {NodeType.ASSET.value, NodeType.PERSON.value}:
        node = PostgresGraphReadPort._decode_revision(row, payload, owner)
    elif kind == NodeType.RELATION_ASSERTION.value:
        node = _decode_assertion_record(record, owner)
    elif kind in {NodeType.SOURCE.value, NodeType.SOURCE_REVISION.value, NodeType.CONTENT_CHUNK.value}:
        node = decode_source_chain_record({"element_id": record.element_id, "record": record.envelope}, owner_id=owner)
    elif kind == NodeType.CLAIM.value:
        node = _hydrate_correction(NodeType.CLAIM, payload)
    elif kind == NodeType.EVIDENCE.value:
        node = _decode_evidence(row, payload, owner)
    elif kind == NodeType.FACET.value:
        node = _decode_facet(payload)
    else:
        try:
            node = _SnapshotNode(
                id=record.id,
                owner_id=owner,
                node_type=NodeType(kind),
                status=payload.get("status"),
                egress_policy=payload.get("egress_policy"),
                supersedes_id=payload.get("supersedes_id"),
            )
        except (TypeError, ValueError):
            raise GraphReadNotFoundError(_NOT_FOUND) from None
    if node is None:
        raise GraphReadNotFoundError(_NOT_FOUND)
    return node, view


def _relationship(record_value: Any, source: Any, target: Any, owner: str) -> Relationship:
    if isinstance(record_value, str):
        try:
            record_value = json.loads(record_value)
        except (TypeError, ValueError):
            raise GraphReadNotFoundError(_NOT_FOUND) from None
    if (
        not isinstance(record_value, Mapping)
        or record_value.get("record_type") != "relationship"
        or not isinstance(record_value.get("properties"), Mapping)
    ):
        raise GraphReadNotFoundError(_NOT_FOUND)
    properties = record_value["properties"]
    if properties.get("owner_id", owner) != owner:
        raise GraphReadNotFoundError(_NOT_FOUND)
    raw_evidence = properties.get("evidence_ids_json", "[]")
    if isinstance(raw_evidence, str):
        try:
            raw_evidence = json.loads(raw_evidence)
        except (TypeError, ValueError):
            raise GraphReadNotFoundError(_NOT_FOUND) from None
    if not isinstance(raw_evidence, (list, tuple)) or any(not isinstance(item, str) for item in raw_evidence):
        raise GraphReadNotFoundError(_NOT_FOUND)
    expires = properties.get("expires_at")
    if isinstance(expires, str):
        try:
            expires = datetime.fromisoformat(expires.replace("Z", "+00:00"))
        except ValueError:
            raise GraphReadNotFoundError(_NOT_FOUND) from None
    try:
        return Relationship(
            owner_id=owner,
            source_id=source.id,
            relation=record_value.get("type"),
            target_id=target.id,
            source_kind=source.node_type,
            target_kind=target.node_type,
            source_owner_id=source.owner_id,
            target_owner_id=target.owner_id,
            status=properties.get("status", RelationshipStatus.PROPOSED.value),
            confidence=properties.get("confidence"),
            evidence_ids=tuple(raw_evidence),
            expires_at=expires,
            provenance=Provenance(),
        )
    except (TypeError, ValueError):
        raise GraphReadNotFoundError(_NOT_FOUND) from None


def _query_rows(fetch_rows: Callable, sql: str, params: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    try:
        rows = tuple(fetch_rows(sql, params))
    except Exception as error:
        raise GraphReadUnavailableError("Postgres graph search is unavailable") from error
    if any(not isinstance(row, Mapping) for row in rows):
        raise GraphReadUnavailableError("Postgres graph search returned invalid rows")
    return rows


class PostgresGraphSearchPort:
    """Owner-bound hybrid retrieval and bounded current graph expansion."""

    def __init__(
        self,
        fetch_rows: Callable[[str, Mapping[str, Any]], Sequence[Mapping[str, Any]]],
        *,
        owner_id: str,
        search_models: SearchModels | None = None,
        query_tokenizer: Callable[[str], str] | None = None,
    ) -> None:
        if not callable(fetch_rows):
            raise TypeError("fetch_rows must be callable")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id is required")
        self._fetch_rows = fetch_rows
        self._owner_id = owner_id.strip()
        self._models = search_models
        if query_tokenizer is not None and not callable(query_tokenizer):
            raise TypeError("query_tokenizer must be callable")
        self._query_tokenizer = query_tokenizer or Neo4jGraphReadService._fulltext_query
        self._fetcher = PostgresGraphReadPort(fetch_rows, owner_id=self._owner_id)
        self._mcp_reads = McpReadSurface(self._fetcher)
        self._briefs = PostgresGraphBriefReadService(fetch_rows, owner_id=self._owner_id)

    @property
    def owner_id(self) -> str:
        return self._owner_id

    def search(
        self,
        query: str,
        *,
        owner_id: str,
        limit: int = 20,
        cursor: str | None = None,
        timeout_ms: int = 1_000,
    ) -> SearchPage:
        """Synchronous injected-model adapter for unit/local callers."""
        owner, _normalized_query = self._validate_basic_request(
            query, owner_id=owner_id, limit=limit, cursor=cursor, timeout_ms=timeout_ms,
        )
        if owner != self._owner_id:
            raise GraphReadNotFoundError("node was not found")
        if self._models is None:
            raise GraphReadUnavailableError("Postgres graph search model is unavailable")
        embedding = self._models.embed_query(query)
        prepared = self.prepare_search(
            query, owner_id=owner, embedding=embedding, limit=limit,
            cursor=cursor, timeout_ms=timeout_ms,
        )
        scores = self._models.rerank(query, prepared.rerank_contexts) if prepared.rerank_contexts else ()
        return self.finish_search(prepared, rerank_scores=scores, timeout_ms=timeout_ms)

    def prepare_search(
        self,
        query: str,
        *,
        owner_id: str,
        embedding: Sequence[float],
        limit: int = 20,
        cursor: str | None = None,
        timeout_ms: int = 1_000,
        exclude_result_ids: Sequence[str] = (),
        expansion_seed_ids: Sequence[str] = (),
    ) -> PreparedSearch:
        owner, normalized_query, vector = self._validate_request(
            query, owner_id=owner_id, embedding=embedding, limit=limit, cursor=cursor, timeout_ms=timeout_ms,
        )
        if owner != self._owner_id:
            raise GraphReadNotFoundError("node was not found")
        if (
            not isinstance(exclude_result_ids, Sequence)
            or isinstance(exclude_result_ids, (str, bytes))
            or any(not isinstance(identity, str) or not identity.strip() or len(identity) > 200
                   for identity in exclude_result_ids)
        ):
            raise GraphReadError("excluded result IDs are invalid")
        excluded = tuple(dict.fromkeys(identity.strip() for identity in exclude_result_ids))
        if (
            not isinstance(expansion_seed_ids, Sequence)
            or isinstance(expansion_seed_ids, (str, bytes))
            or len(expansion_seed_ids) > 1
            or any(not isinstance(identity, str) or not identity.strip() or len(identity) > 200
                   for identity in expansion_seed_ids)
        ):
            raise GraphReadError("expansion seed IDs are invalid")
        expansion_seeds = tuple(dict.fromkeys(identity.strip() for identity in expansion_seed_ids))
        if not set(expansion_seeds).issubset(excluded):
            raise GraphReadError("expansion seeds must be suppressed from visible results")
        page, candidate_rows = self._search_page(
            normalized_query, owner_id=owner, embedding=vector, limit=limit, cursor=cursor,
            timeout_ms=timeout_ms, exclude_result_ids=excluded,
            expansion_seed_ids=expansion_seeds,
        )
        rerank_hits = page.hits[:_CANDIDATE_LIMIT]
        contexts = tuple(self._safe_context(hit, owner) for hit in rerank_hits)
        hashes = {hit.node.id: sha256(context.encode("utf-8")).hexdigest()
                  for hit, context in zip(rerank_hits, contexts, strict=True)}
        return PreparedSearch(
            owner_id=owner,
            query=normalized_query,
            embedding=vector,
            limit=limit,
            cursor=cursor,
            candidate_rows=tuple(dict(row) for row in candidate_rows),
            page=page,
            rerank_ids=tuple(hit.node.id for hit in rerank_hits),
            rerank_contexts=contexts,
            context_hashes=hashes,
            excluded_result_ids=excluded,
            expansion_seed_ids=expansion_seeds,
        )

    def finish_search(
        self,
        prepared: PreparedSearch,
        *,
        rerank_scores: Sequence[float] | None,
        timeout_ms: int = 1_000,
    ) -> SearchPage:
        if not isinstance(prepared, PreparedSearch) or prepared.owner_id != self._owner_id:
            raise GraphReadError("prepared search owner does not match")
        if rerank_scores is not None and len(rerank_scores) != len(prepared.rerank_ids):
            raise GraphReadError("reranker returned an invalid score count")
        if rerank_scores is not None and any(
            isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(float(score))
            for score in rerank_scores
        ):
            raise GraphReadError("reranker returned invalid scores")

        current_page, _rows = self._search_page(
            prepared.query, owner_id=prepared.owner_id, embedding=prepared.embedding,
            limit=prepared.limit, cursor=prepared.cursor, timeout_ms=timeout_ms,
            exclude_result_ids=prepared.excluded_result_ids,
            expansion_seed_ids=prepared.expansion_seed_ids,
        )
        current_contexts = tuple(self._safe_context(hit, prepared.owner_id)
                                  for hit in current_page.hits[:_CANDIDATE_LIMIT])
        current_ids = tuple(hit.node.id for hit in current_page.hits[:_CANDIDATE_LIMIT])
        current_hashes = {
            node_id: sha256(context.encode("utf-8")).hexdigest()
            for node_id, context in zip(current_ids, current_contexts, strict=True)
        }
        if (
            rerank_scores is None
            or current_ids != prepared.rerank_ids
            or current_hashes != dict(prepared.context_hashes)
        ):
            return self._page(current_page.hits, prepared.limit, prepared.cursor, current_page.next_cursor)
        ordered_top = sorted(
            zip(prepared.rerank_ids, rerank_scores, strict=True),
            key=lambda item: (-float(item[1]), prepared.rerank_ids.index(item[0]), item[0]),
        )
        reranked_ids = [item[0] for item in ordered_top]
        tail = [hit.node.id for hit in current_page.hits if hit.node.id not in set(prepared.rerank_ids)]
        hits_by_id = {hit.node.id: hit for hit in current_page.hits}
        ordered_ids = reranked_ids + tail
        total_visible = len(ordered_ids) + (1 if current_page.next_cursor is not None else 0)
        normalized_hits = tuple(
            replace(hits_by_id[node_id], score=(total_visible - index) / total_visible)
            for index, node_id in enumerate(ordered_ids)
        )
        return self._page(normalized_hits, prepared.limit, prepared.cursor, current_page.next_cursor)

    @staticmethod
    def _page(hits: Sequence[SearchHit], limit: int, cursor: str | None, next_cursor: str | None) -> SearchPage:
        offset = 0
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor.isdigit():
                raise GraphReadError("cursor must be a non-negative integer")
            offset = int(cursor)
        page = tuple(hits[offset:offset + limit])
        next_value = str(offset + limit) if offset + limit < len(hits) or next_cursor is not None else None
        return SearchPage(page, next_value)

    def _search_page(
        self,
        query: str,
        *,
        owner_id: str,
        embedding: tuple[float, ...],
        limit: int,
        cursor: str | None,
        timeout_ms: int,
        exclude_result_ids: Sequence[str] = (),
        expansion_seed_ids: Sequence[str] = (),
    ) -> tuple[SearchPage, tuple[Mapping[str, Any], ...]]:
        try:
            lexical_query = self._query_tokenizer(query)
        except (TypeError, ValueError):
            raise GraphReadError("query has no lexical terms") from None
        if not isinstance(lexical_query, str) or not lexical_query or len(lexical_query) > 8192:
            raise GraphReadError("query has invalid lexical terms")
        rows = _query_rows(self._fetch_rows, _SEARCH_CANDIDATES, {
            "owner_id": owner_id,
            "query": lexical_query,
            "seed_limit": _CANDIDATE_LIMIT,
            "embedding": "[" + ",".join(format(value, ".8g") for value in embedding) + "]",
        })
        if len(rows) > _CANDIDATE_LIMIT:
            raise GraphReadUnavailableError("Postgres graph search exceeded its candidate bound")
        candidates = self._validated_candidates(rows, owner_id)
        excluded = frozenset(exclude_result_ids)
        snapshot, node_views, result_ids = self._hydrate_snapshot(
            candidates, owner_id, extra_seed_ids=expansion_seed_ids,
        )
        # An exact-title hit remains a hybrid seed so its connected topic
        # matches are available on continuation; it is suppressed only as a
        # visible result because the first page already returned it.
        result_ids.difference_update(excluded)
        scores = {row["node_id"]: float(row["score"]) for row, _view in candidates}
        for seed_id in expansion_seed_ids:
            view = node_views.get(seed_id)
            projection = None if view is None else McpReadSurface._project_view(view)
            if projection is not None and projection.get("title") == query:
                scores[seed_id] = max(scores.get(seed_id, 0.0), 1.0)
        page = GraphReadService.expand_ranked_candidates(
            snapshot,
            candidate_scores=scores,
            owner_id=owner_id,
            limit=_MAX_RESULT_HITS,
            cursor=None,
            timeout_ms=timeout_ms,
            node_views=node_views,
            result_node_ids=result_ids,
        )
        if page.next_cursor is not None:
            raise GraphReadUnavailableError("Postgres graph search exceeded its result bound")
        return page, tuple(row for row, _view in candidates)

    def _validated_candidates(
        self, rows: Sequence[Mapping[str, Any]], owner: str,
    ) -> tuple[tuple[Mapping[str, Any], NodeView], ...]:
        by_id: dict[str, Mapping[str, Any]] = {}
        for row in rows:
            node_id = row.get("node_id")
            if (
                row.get("owner_id") != owner or row.get("egress_policy") != EgressPolicy.SHAREABLE.value
                or row.get("is_current") is not True or row.get("deleted") is not False
                or row.get("model_id") != _EMBEDDING_MODEL
                or not isinstance(node_id, str) or not node_id or node_id in by_id
                or not isinstance(row.get("element_id"), str)
                or not isinstance(row.get("search_text"), str)
                or not _is_sha256(row.get("document_hash"))
                or isinstance(row.get("score"), bool) or not isinstance(row.get("score"), (int, float))
                or not math.isfinite(float(row.get("score"))) or float(row.get("score")) <= 0
            ):
                raise GraphReadUnavailableError("Postgres graph search returned invalid candidates")
            if row.get("node_type") == NodeType.RELATION_ASSERTION.value:
                raise GraphReadUnavailableError("Postgres graph search returned a relation assertion")
            by_id[node_id] = row
        ordered = sorted(by_id.values(), key=lambda row: (-float(row["score"]), row["node_id"]))
        current_views = self._fetcher.fetch_many(tuple(by_id), owner_id=owner)
        validated: list[tuple[Mapping[str, Any], NodeView]] = []
        for candidate in ordered:
            try:
                view = current_views.get(candidate["node_id"])
                if view is None:
                    continue
                projection = McpReadSurface._project_view(view)
                if (
                    projection is None or view.node_type != candidate.get("node_type")
                    or public_search_text(view) != candidate.get("search_text")
                    or public_search_hash(view) != candidate.get("document_hash")
                ):
                    continue
            except GraphReadNotFoundError:
                continue
            validated.append((candidate, view))
        return tuple(validated)

    def exact_title_match(
        self,
        query: str,
        *,
        owner_id: str,
        lexical_query: str,
    ) -> NodeView | None:
        """Return one canonical exact-title result without graph expansion.

        Ambiguous, stale, private, or otherwise noncanonical matches fall back
        to the normal hybrid search path. The SQL query uses the same indexed
        Japanese lexical projection as general search and bounds candidates to
        two before canonical validation. The lexical window reads one extra row
        so a saturated window cannot make a non-unique title appear unique.
        """
        owner, normalized_query = self._validate_basic_request(
            query, owner_id=owner_id, limit=1, cursor=None, timeout_ms=1_000,
        )
        if owner != self._owner_id:
            raise GraphReadNotFoundError(_NOT_FOUND)
        if not isinstance(lexical_query, str) or not lexical_query or len(lexical_query) > 8192:
            raise GraphReadError("query has invalid lexical terms")
        rows = _query_rows(self._fetch_rows, _EXACT_TITLE_CANDIDATES, {
            "owner_id": owner,
            "title": normalized_query,
            "query": lexical_query,
            "candidate_limit": _EXACT_TITLE_CANDIDATE_LIMIT + 1,
        })
        if len(rows) > 2:
            raise GraphReadUnavailableError("Postgres graph search exceeded its exact-title bound")
        if len(rows) != 1:
            return None
        candidate_count = rows[0].get("lexical_candidate_count")
        if (
            type(candidate_count) is not int
            or candidate_count < len(rows)
            or candidate_count > _EXACT_TITLE_CANDIDATE_LIMIT
        ):
            return None
        validated = self._validated_candidates(rows, owner)
        if len(validated) != 1:
            return None
        _candidate, view = validated[0]
        projection = McpReadSurface._project_view(view)
        if projection is None or projection.get("title") != normalized_query:
            return None
        return view

    def _safe_context(self, hit: SearchHit, owner: str) -> str:
        projection = McpReadSurface._project_view(hit.node)
        if projection is None:
            raise GraphReadNotFoundError(_NOT_FOUND)
        safe_fields = projection.get("fields")
        safe_view = NodeView(
            id=hit.node.id, node_type=hit.node.node_type, owner_id=owner,
            title=str(projection["title"]), snippet=str(projection["snippet"]),
            status=hit.node.status, revision=hit.node.revision,
            fields=safe_fields,
        )
        safe_evidence = self._mcp_reads._shareable_evidence_ids(hit.evidence_ids, owner_id=owner)
        safe_hit = replace(hit, node=safe_view, evidence_ids=safe_evidence)
        if hit.path and not self._mcp_reads._shareable_relation_path(hit, owner_id=owner):
            safe_hit = replace(safe_hit, path=(), relation_path=())
        elif hit.relation_path and not self._mcp_reads._project_semantic_relation_path(hit, owner_id=owner):
            safe_hit = replace(safe_hit, relation_path=())
        return Neo4jGraphReadService._candidate_context(
            safe_hit.node.id, safe_hit.node,
            {safe_hit.node.id: safe_hit.relation_path},
            {safe_hit.node.id: safe_hit.evidence_ids},
        )

    @staticmethod
    def _validate_basic_request(query, *, owner_id, limit, cursor, timeout_ms):
        if not isinstance(query, str) or not query.strip() or len(query) > 512:
            raise GraphReadError("query must be a non-empty string of at most 512 characters")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise GraphReadError("owner_id is required")
        owner = owner_id.strip()
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
            raise GraphReadError("limit must be between 1 and 50")
        if cursor is not None and (not isinstance(cursor, str) or not cursor.isdigit()):
            raise GraphReadError("cursor must be a non-negative integer")
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or not 1 <= timeout_ms <= 30_000:
            raise GraphReadError("timeout_ms must be between 1 and 30000")
        return owner, query.strip()

    @classmethod
    def _validate_request(cls, query, *, owner_id, embedding, limit, cursor, timeout_ms):
        owner, normalized_query = cls._validate_basic_request(
            query, owner_id=owner_id, limit=limit, cursor=cursor, timeout_ms=timeout_ms,
        )
        if (
            not isinstance(embedding, (tuple, list)) or len(embedding) != _EMBEDDING_DIMENSIONS
            or any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)) for value in embedding)
        ):
            raise GraphReadError("query embedding is invalid")
        return owner, normalized_query, tuple(float(value) for value in embedding)

    def _hydrate_snapshot(self, candidates, owner, *, extra_seed_ids=()):
        seed_ids = tuple(dict.fromkeys((
            *(row["node_id"] for row, _view in candidates),
            *extra_seed_ids,
        )))
        return self._hydrate_ids(seed_ids, owner)

    def fetch_relation_assertion(self, node_id: str, *, owner_id: str):
        if owner_id != self._owner_id:
            raise GraphReadNotFoundError(_NOT_FOUND)
        snapshot, _, _ = self._hydrate_ids((node_id,), owner_id, assertion_only=True)
        return GraphReadService.relation_assertion_from_snapshot(snapshot, node_id, owner_id=owner_id)

    def _hydrate_ids(self, seed_ids, owner, *, assertion_only=False):
        if not seed_ids:
            return GraphReadSnapshot((), (), (), (), ()), {}, set()
        records: dict[str, _Record] = {}
        edge_rows: dict[str, Mapping[str, Any]] = {}
        decoded_edge_endpoints: dict[str, tuple[_Record, Any, NodeView | None]] = {}

        def add_record(record: _Record) -> None:
            if record.owner_id != owner or not record.id:
                raise GraphReadNotFoundError(_NOT_FOUND)
            prior = records.get(record.id)
            if prior is not None:
                if prior.element_id != record.element_id or prior.envelope != record.envelope:
                    raise GraphReadNotFoundError(_NOT_FOUND)
                return
            records[record.id] = record
            if len(records) > _MAX_SNAPSHOT_NODES:
                raise GraphReadUnavailableError("Postgres graph search exceeded its snapshot bound")

        def load_nodes(node_ids: Sequence[str]) -> None:
            ids = tuple(dict.fromkeys(item for item in node_ids if isinstance(item, str) and item))
            if not ids:
                return
            rows = _query_rows(self._fetch_rows, _READ_NODE_ROWS, {
                "owner_id": owner, "node_ids": list(ids), "row_limit": _MAX_SNAPSHOT_NODES + 1,
            })
            if len(rows) > _MAX_SNAPSHOT_NODES:
                raise GraphReadUnavailableError("Postgres graph search exceeded its node bound")
            for row in rows:
                add_record(_record_from_row(row))

        def load_families(node_ids: Sequence[str]) -> None:
            ids = tuple(dict.fromkeys(item for item in node_ids if isinstance(item, str) and item))
            ids = tuple(
                node_id for node_id in ids
                if node_id not in records or records[node_id].node_type in _FAMILY_NODE_TYPES
            )
            if not ids:
                return
            rows = _query_rows(self._fetch_rows, _READ_NODE_FAMILIES, {
                "owner_id": owner,
                "node_ids": list(ids),
                "max_depth": _MAX_FAMILY_DEPTH,
                "row_limit": _MAX_FAMILY_ROWS + 1,
            })
            if len(rows) > _MAX_FAMILY_ROWS or any(
                type(row.get("depth")) is not int or row["depth"] != 0 for row in rows
            ):
                raise GraphReadUnavailableError("Postgres graph search exceeded its revision-family bound")
            family_records = tuple(_record_from_row(row) for row in rows)
            _validate_revision_family_depth(family_records, ids, owner)
            for record in family_records:
                add_record(record)

        def load_edges(
            node_ids: Sequence[str], *, edge_types: Sequence[str] | frozenset[str],
        ) -> tuple[Mapping[str, Any], ...]:
            ids = tuple(dict.fromkeys(item for item in node_ids if isinstance(item, str) and item))
            allowed_edge_types = frozenset(edge_types)
            if not ids or not allowed_edge_types:
                return ()
            rows = _query_rows(self._fetch_rows, _READ_NEIGHBORHOOD_EDGES, {
                "owner_id": owner, "node_ids": list(ids),
                "edge_types": sorted(allowed_edge_types),
                "row_limit": _MAX_SNAPSHOT_EDGES + 1,
            })
            if len(rows) > _MAX_SNAPSHOT_EDGES:
                raise GraphReadUnavailableError("Postgres graph search exceeded its edge bound")
            accepted_rows: list[Mapping[str, Any]] = []

            def endpoint_is_canonical(record: _Record) -> bool:
                if record.owner_id != owner or not record.id:
                    return False
                prior_record = records.get(record.id)
                if prior_record is not None and (
                    prior_record.element_id != record.element_id
                    or prior_record.envelope != record.envelope
                ):
                    raise GraphReadNotFoundError(_NOT_FOUND)
                cached = decoded_edge_endpoints.get(record.id)
                if cached is not None:
                    if (
                        cached[0].element_id != record.element_id
                        or cached[0].envelope != record.envelope
                    ):
                        raise GraphReadNotFoundError(_NOT_FOUND)
                    return True
                try:
                    node, view = _decode_node(record, owner, allow_noncurrent_history=True)
                except (GraphReadError, ValueError, TypeError, KeyError):
                    return False
                decoded_edge_endpoints[record.id] = (record, node, view)
                return True

            for row in rows:
                edge_id = row.get("edge_element_id")
                edge = row.get("edge_record")
                if not isinstance(edge_id, str) or not edge_id:
                    raise GraphReadNotFoundError(_NOT_FOUND)
                parsed_edge = _record(edge, expected_type="relationship", element_id=edge_id)
                if parsed_edge.envelope.get("type") not in allowed_edge_types:
                    continue
                # Match the local graph view contract: legacy relationships may
                # omit owner_id, but an explicitly foreign edge is never used,
                # even when both endpoint nodes belong to this owner.
                if parsed_edge.properties.get("owner_id") not in (None, owner):
                    continue
                if (
                    parsed_edge.envelope.get("start_node_element_id") != row.get("source_element_id")
                    or parsed_edge.envelope.get("end_node_element_id") != row.get("target_element_id")
                ):
                    continue
                try:
                    source_record = _record(
                        row.get("source_record"), expected_type="node",
                        element_id=row.get("source_element_id"),
                    )
                    target_record = _record(
                        row.get("target_record"), expected_type="node",
                        element_id=row.get("target_element_id"),
                    )
                except GraphReadError:
                    # A malformed endpoint invalidates this path only. It must
                    # not turn unrelated, valid search candidates into 404s.
                    continue

                if not endpoint_is_canonical(source_record) or not endpoint_is_canonical(target_record):
                    continue
                add_record(source_record)
                add_record(target_record)
                prior = edge_rows.get(edge_id)
                normalized = dict(row)
                normalized["edge_record"] = parsed_edge.envelope
                if prior is not None and prior != normalized:
                    raise GraphReadNotFoundError(_NOT_FOUND)
                edge_rows[edge_id] = normalized
                accepted_rows.append(row)
                if len(edge_rows) > _MAX_SNAPSHOT_EDGES:
                    raise GraphReadUnavailableError("Postgres graph search exceeded its edge bound")
            return tuple(accepted_rows)

        load_nodes(seed_ids)
        if assertion_only:
            assertion = records.get(seed_ids[0])
            if assertion is None or assertion.node_type != NodeType.RELATION_ASSERTION.value:
                raise GraphReadNotFoundError(_NOT_FOUND)
        load_families(seed_ids)

        # Walk at most two graph hops. RelationAssertions are treated as one
        # semantic hop by reading their canonical endpoint IDs from the stored
        # payload; their validity is decided later by GraphReadService.
        frontier = set(seed_ids)
        for _depth in range(0 if assertion_only else 2):
            next_frontier: set[str] = set()
            rows = load_edges(
                sorted(frontier), edge_types=_SEARCHABLE_EDGE_TYPES | _ASSERTION_EDGE_TYPES,
            )
            for row in rows:
                edge = _record(row["edge_record"], expected_type="relationship", element_id=row["edge_element_id"])
                edge_type = edge.envelope.get("type")
                source = _record(row["source_record"], expected_type="node", element_id=row["source_element_id"])
                target = _record(row["target_record"], expected_type="node", element_id=row["target_element_id"])
                source_id, target_id = source.id, target.id
                if not source_id or not target_id:
                    raise GraphReadNotFoundError(_NOT_FOUND)
                if edge_type in _ASSERTION_EDGE_TYPES:
                    assertion = source if source.node_type == NodeType.RELATION_ASSERTION.value else target
                    if assertion.properties.get("status") in NON_CURRENT_STATUSES:
                        continue
                    endpoint_id = target_id if assertion is source else source_id
                    if assertion.node_type != NodeType.RELATION_ASSERTION.value:
                        continue
                    try:
                        payload = parse_node_payload(_node_row(assertion))
                    except GraphReadError:
                        continue
                    from_id, to_id = payload.get("source_id"), payload.get("target_id")
                    if endpoint_id == from_id and isinstance(to_id, str):
                        next_frontier.add(to_id)
                    elif endpoint_id == to_id and isinstance(from_id, str):
                        next_frontier.add(from_id)
                elif edge_type in _SEARCHABLE_EDGE_TYPES:
                    if (
                        source.properties.get("egress_policy") == EgressPolicy.SHAREABLE.value
                        and target.properties.get("egress_policy") == EgressPolicy.SHAREABLE.value
                        and source.properties.get("status") not in NON_CURRENT_STATUSES
                        and target.properties.get("status") not in NON_CURRENT_STATUSES
                    ):
                        if source_id in frontier:
                            next_frontier.add(target_id)
                        if target_id in frontier:
                            next_frontier.add(source_id)
            frontier = next_frontier.difference(seed_ids)
            if not frontier:
                break
            load_nodes(sorted(frontier))
            load_families(sorted(frontier))

        assertion_family_ids = tuple(dict.fromkeys(
            record.properties.get("assertion_family_id")
            for record in records.values()
            if record.node_type == NodeType.RELATION_ASSERTION.value
            and isinstance(record.properties.get("assertion_family_id"), str)
            and record.properties.get("assertion_family_id")
        ))
        if assertion_family_ids:
            family_rows = _query_rows(self._fetch_rows, _READ_ASSERTION_FAMILIES, {
                "owner_id": owner,
                "family_ids": list(assertion_family_ids),
                "row_limit": _MAX_RELATION_ASSERTIONS + 1,
            })
            if len(family_rows) > _MAX_RELATION_ASSERTIONS:
                raise GraphReadUnavailableError("Postgres graph search exceeded its assertion-family bound")
            for row in family_rows:
                add_record(_record_from_row(row))

        assertion_records = tuple(
            record for record in records.values()
            if record.node_type == NodeType.RELATION_ASSERTION.value
        )
        assertion_refs: list[str] = []
        for record in assertion_records:
            payload = parse_node_payload(_node_row(record))
            for key in ("source_id", "target_id", "supersedes_id"):
                value = payload.get(key)
                if isinstance(value, str) and value:
                    assertion_refs.append(value)
            evidence_ids = payload.get("evidence_ids", ())
            if not isinstance(evidence_ids, (list, tuple)) or any(not isinstance(item, str) for item in evidence_ids):
                raise GraphReadNotFoundError(_NOT_FOUND)
            assertion_refs.extend(evidence_ids)
        load_nodes(assertion_refs)

        dependency_ids: list[str] = list(assertion_refs)
        for record in tuple(records.values()):
            if record.node_type == NodeType.EVIDENCE.value:
                payload = parse_node_payload(_node_row(record))
                for key in ("claim_id", "content_chunk_id", "source_revision_id"):
                    value = payload.get(key)
                    if isinstance(value, str) and value:
                        dependency_ids.append(value)
        load_nodes(dependency_ids)
        for record in tuple(records.values()):
            if record.node_type == NodeType.SOURCE_REVISION.value:
                payload = parse_node_payload(_node_row(record))
                value = payload.get("source_id")
                if isinstance(value, str) and value:
                    dependency_ids.append(value)
        load_nodes(dependency_ids)
        load_families(tuple(
            record.id for record in records.values()
            if record.node_type in {NodeType.IDEA.value, NodeType.ASSET.value, NodeType.PERSON.value}
        ))

        # Hydrate the proof and assertion structural edges needed by the shared
        # GraphReadService validator. This closure is bounded by relation IDs
        # and evidence-chain references, never by the whole graph.
        structural_ids = tuple(dict.fromkeys([
            *(record.id for record in assertion_records), *dependency_ids,
        ]))
        if structural_ids:
            load_edges(structural_ids, edge_types=_STRUCTURAL_EDGE_TYPES)

        decoded: dict[str, Any] = {}
        node_views: dict[str, NodeView] = {}
        for identity, record in records.items():
            try:
                cached = decoded_edge_endpoints.get(identity)
                if cached is not None and cached[0].envelope == record.envelope:
                    node, view = cached[1], cached[2]
                else:
                    node, view = _decode_node(record, owner, allow_noncurrent_history=True)
            except GraphReadNotFoundError:
                # A missing proof or classification invalidates its path, not
                # an independently authorized search hit. Never drop a seed,
                # a requested assertion's support or a revision-family guard.
                if not assertion_only and record.node_type == NodeType.RELATION_ASSERTION.value:
                    continue
                if not assertion_only and identity not in seed_ids and record.node_type in {
                    NodeType.EVIDENCE.value, NodeType.FACET.value,
                }:
                    continue
                raise
            if identity in decoded:
                raise GraphReadNotFoundError(_NOT_FOUND)
            decoded[identity] = node
            if view is not None:
                node_views[identity] = view

        briefs_by_root: dict[str, Any] = {}
        idea_briefs: list[Any] = []
        brief_count = 0
        for assertion in (node for node in decoded.values() if isinstance(node, RelationAssertion)):
            if assertion.based_on_brief_id is None:
                continue
            endpoint = next((decoded.get(identity) for identity, kind in (
                (assertion.source_id, assertion.source_kind), (assertion.target_id, assertion.target_kind),
            ) if kind is NodeType.IDEA and isinstance(decoded.get(identity), Idea)), None)
            if endpoint is None:
                continue
            chain = GraphReadService._idea_chain(endpoint, decoded)
            if not chain:
                continue
            root_id = chain[0].id
            if root_id in briefs_by_root:
                continue
            if len(briefs_by_root) >= _MAX_BRIEF_ROOTS:
                raise GraphReadUnavailableError("Postgres graph search exceeded its Brief-lineage bound")
            try:
                history = self._briefs._read_brief_history(owner, root_id)
            except GraphReadNotFoundError:
                continue
            brief_count += len(history)
            if brief_count > _MAX_BRIEF_HISTORY_TOTAL:
                raise GraphReadUnavailableError("Postgres graph search exceeded its Brief-history bound")
            if history:
                idea_briefs.extend(history)
                briefs_by_root[root_id] = history[-1]

        structural_edges: list[tuple[str, str, str]] = []
        relations: list[Relationship] = []
        for edge_row in edge_rows.values():
            edge = _record(edge_row["edge_record"], expected_type="relationship", element_id=edge_row["edge_element_id"])
            edge_type = edge.envelope.get("type")
            source_record = _record(edge_row["source_record"], expected_type="node", element_id=edge_row["source_element_id"])
            target_record = _record(edge_row["target_record"], expected_type="node", element_id=edge_row["target_element_id"])
            source_id, target_id = source_record.id, target_record.id
            if edge_type in _STRUCTURAL_EDGE_TYPES:
                if source_id and target_id:
                    structural_edges.append((source_id, str(edge_type), target_id))
                continue
            if edge_type not in _SEARCHABLE_EDGE_TYPES:
                continue
            source = decoded.get(source_id)
            target = decoded.get(target_id)
            if (
                source is None or target is None
                or source_id not in node_views or target_id not in node_views
                or McpReadSurface._project_view(node_views[source_id]) is None
                or McpReadSurface._project_view(node_views[target_id]) is None
            ):
                continue
            try:
                relations.append(_relationship(edge.envelope, source, target, owner))
            except GraphReadNotFoundError:
                continue

        snapshot = GraphReadSnapshot(
            nodes=tuple(decoded.values()),
            relations=tuple(relations),
            structural_edges=tuple(structural_edges),
            idea_briefs=tuple(idea_briefs),
            latest_idea_briefs=tuple(briefs_by_root.items()),
        )
        result_ids = {
            identity for identity, view in node_views.items()
            if McpReadSurface._project_view(view) is not None
        }
        return snapshot, node_views, result_ids


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(char in "0123456789abcdef" for char in value)
