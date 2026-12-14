"""Deterministic owner-scoped graph + full-text read contract."""

from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import datetime, timezone
from enum import Enum
import json
import math
from time import monotonic
from types import MappingProxyType
from typing import Any, Mapping, Protocol

from .founder_graph import (
    ContentChunk,
    Claim,
    EgressPolicy,
    Evidence,
    Asset,
    asset_revision_classification_valid,
    Idea,
    NodeType,
    Source,
    SourceRevision,
    RelationAssertion,
    RelationAssertionBasis,
    RelationAssertionEdgeType,
    Relationship,
    RelationshipStatus,
    Status,
    DomainValidationError,
    relation_assertion_structural_edges,
)
from .founder_graph_read_contract import (
    FIELD_ALLOWLIST,
    NON_CURRENT_STATUSES,
    tokens,
)
from .founder_graph_lifecycle_resolver import (
    resolve_restored_asset_reference,
    resolve_restored_idea_reference,
)
from .founder_graph_write import GraphReadSnapshot, InMemoryGraphWriteService
from .idea_brief import SECTION_TITLES
from .idea_brief_read_projection import (
    brief_support_locator_is_valid,
    brief_section_has_readable_body,
    project_brief_support_quote,
    project_idea_brief_for_read,
)
from .source_citations import citation_metadata


class GraphReadError(Exception):
    """Base class for recoverable local read failures."""


class GraphReadUnavailableError(GraphReadError):
    """The local graph service is stopped or cannot accept a read."""


class GraphReadNotFoundError(GraphReadError):
    """The requested node is absent or belongs to another owner."""


class GraphReadTimeoutError(GraphReadError):
    """The read exceeded its bounded local time budget."""


@dataclass(frozen=True, slots=True)
class NodeView:
    id: str
    node_type: str
    owner_id: str
    title: str
    snippet: str
    status: str | None
    revision: int
    fields: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class RelationPathStep:
    """One traversed edge, retaining its stored direction and optional identity."""

    from_id: str
    to_id: str
    source_id: str
    predicate: str
    target_id: str
    traversal_direction: str
    evidence_ids: tuple[str, ...] = ()
    basis: str = RelationAssertionBasis.EXTERNAL_EVIDENCE.value
    status: str | None = None
    confidence: float | None = None
    valid_from: str | None = None
    expires_at: str | None = None
    relation_assertion_id: str | None = None
    based_on_brief_id: str | None = None
    based_on_brief_section_index: int | None = None
    based_on_brief_revision: int | None = None
    based_on_brief_quote_start: int | None = None
    based_on_brief_quote_end: int | None = None
    support_quote: str | None = None

    @classmethod
    def from_relationship(
        cls,
        relationship: Relationship,
        *,
        from_id: str,
        to_id: str,
    ) -> "RelationPathStep":
        """Describe a legacy Relationship without inventing an assertion ID."""

        status = relationship.status.value if isinstance(relationship.status, Enum) else relationship.status
        return cls(
            from_id=from_id,
            to_id=to_id,
            source_id=relationship.source_id,
            predicate=relationship.relation.value,
            target_id=relationship.target_id,
            traversal_direction="outgoing" if from_id == relationship.source_id else "incoming",
            evidence_ids=tuple(relationship.evidence_ids),
            status=status,
            confidence=relationship.confidence,
            valid_from=None,
            expires_at=relationship.expires_at.isoformat() if relationship.expires_at is not None else None,
            relation_assertion_id=None,
        )


@dataclass(frozen=True, slots=True)
class SearchHit:
    node: NodeView
    score: float
    path: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()
    relation_path: tuple[RelationPathStep, ...] = ()


@dataclass(frozen=True, slots=True)
class SearchPage:
    hits: tuple[SearchHit, ...]
    next_cursor: str | None


class GraphReadPort(Protocol):
    """The read-only service contract consumed by the MCP composition layer."""

    @property
    def owner_id(self) -> str:
        """The single local owner this service is allowed to read."""

    def search(
        self,
        query: str,
        *,
        owner_id: str,
        limit: int = 20,
        cursor: str | None = None,
        timeout_ms: int = 1_000,
    ) -> SearchPage:
        """Return an owner-scoped search page."""

    def fetch(self, node_id: str, *, owner_id: str) -> NodeView:
        """Fetch one owner-scoped node view."""

    def fetch_idea_brief(self, idea_id: str, *, owner_id: str) -> dict[str, Any]:
        """Fetch the latest shareable brief for one current Idea revision."""

    def fetch_relation_assertion(self, node_id: str, *, owner_id: str) -> RelationPathStep:
        """Fetch one current, grounded, shareable relation assertion."""

    def facet_region(self, root_facet_id: str, *, owner_id: str, max_facet_depth: int = 0) -> tuple[Any, ...]:
        """Return current shareable entities assigned within one Facet region."""

    def search_facets(
        self, query: str, *, owner_id: str, limit: int = 20, cursor: str | None = None,
    ) -> SearchPage:
        """Search only current, shareable Facets before applying pagination."""


_FIELD_ALLOWLIST = FIELD_ALLOWLIST
_NON_CURRENT = NON_CURRENT_STATUSES


def _json_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    if is_dataclass(value):
        return {field.name: _json_value(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, set, frozenset)):
        return [_json_value(item) for item in value]
    return value


def _node_view(node: Any) -> NodeView:
    node_type = node.node_type if isinstance(node.node_type, NodeType) else NodeType(node.node_type)
    fields_to_copy = _FIELD_ALLOWLIST[node_type]
    if node_type is NodeType.EVIDENCE and getattr(node, "content_chunk_id", None) is not None:
        fields_to_copy = ("polarity", "confidence", "content_hash", "status", "egress_policy")
    values = {
        field_name: _json_value(getattr(node, field_name))
        for field_name in fields_to_copy
        if hasattr(node, field_name)
    }
    if node_type is NodeType.ASSET and isinstance(node, Asset):
        # Older payloads predate the explicit field but have a stable fallback
        # exposed by Asset.category. Keep local and MCP reads consistent.
        values["home_category"] = _json_value(node.category)
    status = values.get("status")
    status_value = status if isinstance(status, str) else None
    title = next(
        (str(values[key]) for key in ("title", "name", "display_name", "text", "purpose", "path") if values.get(key)),
        str(node.id),
    )
    snippet_source = next(
        (str(values[key]) for key in ("summary", "description", "content", "excerpt", "text", "purpose") if values.get(key)),
        title,
    )
    revision = values.get("revision", getattr(node, "revision", 0))
    if not isinstance(revision, int):
        revision = 0
    return NodeView(
        id=str(node.id),
        node_type=node_type.value,
        owner_id=str(node.owner_id),
        title=title,
        snippet=snippet_source[:320],
        status=status_value,
        revision=revision,
        fields=MappingProxyType(values),
    )


_tokens = tokens


class GraphReadService:
    """Read-only view over a GraphWriteService snapshot."""

    def __init__(self, writes: InMemoryGraphWriteService) -> None:
        self._writes = writes

    @property
    def owner_id(self) -> str:
        """Expose the owner used by the underlying write snapshot."""

        return self._writes.owner_id

    def search(
        self,
        query: str,
        *,
        owner_id: str,
        limit: int = 20,
        cursor: str | None = None,
        timeout_ms: int = 1_000,
    ) -> SearchPage:
        if not isinstance(query, str) or not query.strip() or len(query) > 512:
            raise GraphReadError("query must be a non-empty string of at most 512 characters")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
            raise GraphReadError("limit must be between 1 and 50")
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or not 1 <= timeout_ms <= 30_000:
            raise GraphReadError("timeout_ms must be between 1 and 30000")
        started = monotonic()
        owner = owner_id.strip() if isinstance(owner_id, str) else ""
        if not owner:
            raise GraphReadError("owner_id is required")
        tokens = _tokens(query)
        snapshot = self._writes.read_snapshot()
        node_by_id = {node.id: node for node in snapshot.nodes}
        scores: dict[str, float] = {}
        for node in node_by_id.values():
            self._check_timeout(started, timeout_ms)
            if isinstance(node, RelationAssertion):
                continue
            if not self._visible(node, owner) or (
                isinstance(node, (Idea, Asset)) and not self._current_endpoint(node, owner, node_by_id)
            ):
                continue
            view = _node_view(node)
            haystack = json.dumps(dict(view.fields), ensure_ascii=False, sort_keys=True)
            matched = sum(1 for token in tokens if token in haystack.casefold())
            if matched:
                scores[node.id] = matched / len(tokens) + (0.25 if query.casefold() in haystack.casefold() else 0.0)

        return self.expand_ranked_candidates(
            snapshot,
            candidate_scores=scores,
            owner_id=owner,
            limit=limit,
            cursor=cursor,
            timeout_ms=timeout_ms,
            _started_at=started,
        )

    @classmethod
    def expand_ranked_candidates(
        cls,
        snapshot: GraphReadSnapshot,
        *,
        candidate_scores: Mapping[str, float],
        owner_id: str,
        limit: int = 20,
        cursor: str | None = None,
        timeout_ms: int = 1_000,
        node_views: Mapping[str, NodeView] | None = None,
        result_node_ids: set[str] | frozenset[str] | None = None,
        _started_at: float | None = None,
    ) -> SearchPage:
        """Expand caller-ranked current seeds using the shared graph semantics.

        Persistent readers can supply a bounded, already validated snapshot and
        hybrid candidate scores while keeping the same relationship,
        RelationAssertion, evidence-path, ranking, and pagination behavior as
        the in-memory reader.
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise GraphReadError("limit must be between 1 and 500")
        if not isinstance(timeout_ms, int) or isinstance(timeout_ms, bool) or not 1 <= timeout_ms <= 30_000:
            raise GraphReadError("timeout_ms must be between 1 and 30000")
        offset = cls._cursor(cursor)
        owner = owner_id.strip() if isinstance(owner_id, str) else ""
        if not owner:
            raise GraphReadError("owner_id is required")
        if not isinstance(snapshot, GraphReadSnapshot) or not isinstance(candidate_scores, Mapping):
            raise GraphReadError("a graph snapshot and candidate score mapping are required")
        started = _started_at if _started_at is not None else monotonic()
        node_by_id = {node.id: node for node in snapshot.nodes if isinstance(getattr(node, "id", None), str)}
        if len(node_by_id) != len(snapshot.nodes):
            raise GraphReadError("graph snapshot contains duplicate or invalid node IDs")
        superseded_assets = {
            node.supersedes_id for node in node_by_id.values()
            if isinstance(node, Asset) and node.owner_id == owner and node.supersedes_id
        }
        scores: dict[str, float] = {}
        for node_id, score in candidate_scores.items():
            if (
                not isinstance(node_id, str) or not node_id
                or isinstance(score, bool) or not isinstance(score, (int, float))
                or not math.isfinite(float(score)) or score <= 0
            ):
                raise GraphReadError("candidate scores are invalid")
            node = node_by_id.get(node_id)
            if node is None or not cls._visible(node, owner) or (
                isinstance(node, (Idea, Asset)) and not cls._current_endpoint(node, owner, node_by_id)
            ):
                continue
            scores[node_id] = float(score)

        paths: dict[str, tuple[str, ...]] = {}
        evidence_by_node: dict[str, tuple[str, ...]] = {}
        relation_paths: dict[str, tuple[RelationPathStep, ...]] = {}

        adjacency: dict[str, list[tuple[str, RelationPathStep]]] = {}
        for relation in snapshot.relations:
            cls._check_timeout(started, timeout_ms)
            if relation.owner_id != owner or not relation.is_active():
                continue
            source = node_by_id.get(relation.source_id)
            target = node_by_id.get(relation.target_id)
            if (
                source is None or target is None
                or isinstance(source, RelationAssertion) or isinstance(target, RelationAssertion)
                or not cls._visible(source, owner) or not cls._visible(target, owner)
                or (isinstance(source, Asset) and source.id in superseded_assets)
                or (isinstance(target, Asset) and target.id in superseded_assets)
            ):
                continue
            adjacency.setdefault(relation.source_id, []).append((
                relation.target_id,
                RelationPathStep.from_relationship(relation, from_id=source.id, to_id=target.id),
            ))
            adjacency.setdefault(relation.target_id, []).append((
                relation.source_id,
                RelationPathStep.from_relationship(relation, from_id=target.id, to_id=source.id),
            ))

        cls._add_formal_assertion_edges(
            adjacency, snapshot, node_by_id, owner, datetime.now(timezone.utc), started, timeout_ms,
        )

        frontier = set(scores)
        for _depth in range(1, 3):
            next_frontier: set[str] = set()
            for current_id in sorted(frontier):
                cls._check_timeout(started, timeout_ms)
                current_score = scores[current_id]
                current_path = paths.get(current_id, ())
                current_evidence = evidence_by_node.get(current_id, ())
                for neighbor_id, step in sorted(
                    adjacency.get(current_id, ()),
                    key=lambda item: (
                        item[0], item[1].predicate, item[1].evidence_ids,
                        item[1].relation_assertion_id or "",
                    ),
                ):
                    if neighbor_id in current_path[0::2]:
                        continue
                    neighbor = node_by_id.get(neighbor_id)
                    if neighbor is None or not cls._visible(neighbor, owner):
                        continue
                    candidate_score = current_score * 0.5
                    candidate_path = current_path + (step.predicate, neighbor_id) if current_path else (current_id, step.predicate, neighbor_id)
                    previous_score = scores.get(neighbor_id)
                    if previous_score is not None and candidate_score <= previous_score:
                        continue
                    scores[neighbor_id] = candidate_score
                    paths[neighbor_id] = candidate_path
                    relation_paths[neighbor_id] = (*relation_paths.get(current_id, ()), step)
                    evidence_by_node[neighbor_id] = tuple(dict.fromkeys((*current_evidence, *step.evidence_ids)))
                    next_frontier.add(neighbor_id)
            frontier = next_frontier
            if not frontier:
                break

        allowed_results = set(result_node_ids) if result_node_ids is not None else None
        ordered_ids = sorted(
            (node_id for node_id in scores if allowed_results is None or node_id in allowed_results),
            key=lambda node_id: (-scores[node_id], node_id),
        )
        page_ids = ordered_ids[offset : offset + limit]
        next_cursor = str(offset + limit) if offset + limit < len(ordered_ids) else None
        return SearchPage(
            tuple(
                SearchHit(
                    (node_views or {}).get(node_id) or _node_view(node_by_id[node_id]),
                    scores[node_id],
                    paths.get(node_id, ()),
                    evidence_by_node.get(node_id, ()),
                    relation_paths.get(node_id, ()),
                )
                for node_id in page_ids
            ),
            next_cursor,
        )

    def fetch(self, node_id: str, *, owner_id: str) -> NodeView:
        node = self._writes.get_node(node_id)
        if node is None or not self._visible(node, owner_id):
            raise GraphReadNotFoundError("node was not found")
        if isinstance(node, (Idea, Asset)):
            snapshot = self._writes.read_snapshot()
            nodes = {candidate.id: candidate for candidate in snapshot.nodes}
            if not self._current_endpoint(node, owner_id, nodes):
                raise GraphReadNotFoundError("node was not found")
        return _node_view(node)

    def facet_region(self, root_facet_id: str, *, owner_id: str, max_facet_depth: int = 0) -> tuple[Any, ...]:
        from .founder_graph_facet_memory_read import facet_region_from_snapshot

        if owner_id != self.owner_id:
            raise GraphReadNotFoundError("Facet region was not found")
        return facet_region_from_snapshot(
            self._writes.read_snapshot(), root_facet_id, owner_id=owner_id,
            max_facet_depth=max_facet_depth,
        )

    def search_facets(
        self, query: str, *, owner_id: str, limit: int = 20, cursor: str | None = None,
    ) -> SearchPage:
        from .founder_graph_facet_memory_read import facet_search_from_snapshot

        if owner_id != self.owner_id:
            raise GraphReadNotFoundError("Facet search was not found")
        return facet_search_from_snapshot(
            self._writes.read_snapshot(), query, owner_id=owner_id, limit=limit, cursor=cursor,
        )

    def fetch_idea_brief(self, idea_id: str, *, owner_id: str) -> dict[str, Any]:
        identifier = idea_id.strip() if isinstance(idea_id, str) else ""
        if not identifier:
            raise GraphReadError("idea_id is required")
        owner = owner_id.strip() if isinstance(owner_id, str) else ""
        if not owner:
            raise GraphReadError("owner_id is required")
        if owner != self.owner_id:
            raise GraphReadNotFoundError("idea brief was not found")

        snapshot = self._writes.read_snapshot()
        ideas = {
            node.id: node for node in snapshot.nodes
            if isinstance(node, Idea) and node.owner_id == owner
        }
        idea = ideas.get(identifier)
        if (
            idea is None
            or not self._visible(idea, owner)
            or idea.egress_policy is not EgressPolicy.SHAREABLE
            or not self._current_endpoint(idea, owner, ideas)
        ):
            raise GraphReadNotFoundError("idea brief was not found")

        root = idea
        seen = {root.id}
        while root.supersedes_id is not None:
            parent = ideas.get(root.supersedes_id)
            if parent is None or parent.id in seen or root.revision != parent.revision + 1:
                raise GraphReadNotFoundError("idea brief was not found")
            seen.add(parent.id)
            root = parent
        chain: list[Idea] = [idea]
        current = idea
        while current.supersedes_id is not None:
            current = ideas[current.supersedes_id]
            chain.append(current)
        chain.reverse()

        latest = dict(snapshot.latest_idea_briefs).get(root.id)
        if (
            latest is None
            or latest.owner_id != owner
            or latest.idea_lineage_root_id != root.id
            or resolve_restored_idea_reference(latest.based_on_idea_id, chain) is not idea
            or latest.egress_policy != EgressPolicy.SHAREABLE.value
        ):
            raise GraphReadNotFoundError("idea brief was not found")

        node_by_id = {node.id: node for node in snapshot.nodes}
        report_projection = project_idea_brief_for_read(latest.report_markdown, latest.sections)
        brief_citations: list[list[dict[str, str]]] = [[] for _ in SECTION_TITLES]
        sections = []
        for section in latest.sections:
            citations = []
            for evidence_id in section.evidence_ids:
                if not self._shareable_current_brief_evidence(
                    evidence_id, owner_id=owner, node_by_id=node_by_id, edges=snapshot.structural_edges,
                ):
                    continue
                evidence = node_by_id[evidence_id]
                revision = node_by_id[evidence.source_revision_id]
                source = node_by_id[revision.source_id]
                metadata = citation_metadata({"locator": source.locator, "title": source.title})
                if metadata is not None:
                    citations.append({**metadata, "source_id": source.id, "evidence_id": evidence.id})
            if 0 <= section.index < len(brief_citations):
                brief_citations[section.index] = citations
            sections.append({
                "index": section.index,
                "title": SECTION_TITLES[section.index],
                "content": report_projection.section_contents[section.index],
                "evidence_ids": [item["evidence_id"] for item in citations],
                "citations": citations,
            })
        result = {
            "brief_id": latest.id,
            "idea_id": idea.id,
            "sections": sections,
            "brief_citations": brief_citations,
            "origin": latest.origin,
            "report_markdown": latest.report_markdown,
        }
        if report_projection.metadata is not None:
            result["report_projection"] = report_projection.metadata
        return result

    @staticmethod
    def _shareable_current_brief_evidence(
        evidence_id: str,
        *,
        owner_id: str,
        node_by_id: Mapping[str, Any],
        edges: tuple[tuple[str, str, str], ...],
    ) -> bool:
        evidence = node_by_id.get(evidence_id)
        if (
            not isinstance(evidence, Evidence)
            or evidence.owner_id != owner_id
            or evidence.status is not Status.ACTIVE
            or evidence.egress_policy is not EgressPolicy.SHAREABLE
            or evidence.claim_id is None
            or evidence.content_chunk_id is None
            or evidence.source_revision_id is None
            or evidence.material_id is not None
            or evidence.excerpt
        ):
            return False
        claim = node_by_id.get(evidence.claim_id)
        chunk = node_by_id.get(evidence.content_chunk_id)
        revision = node_by_id.get(evidence.source_revision_id)
        source = node_by_id.get(revision.source_id) if isinstance(revision, SourceRevision) else None
        if (
            not isinstance(claim, Claim)
            or claim.owner_id != owner_id
            or claim.status is not Status.ACTIVE
            or not isinstance(chunk, ContentChunk)
            or chunk.owner_id != owner_id
            or chunk.status is not Status.ACTIVE
            or not isinstance(revision, SourceRevision)
            or revision.owner_id != owner_id
            or revision.status is not Status.ACTIVE
            or revision.egress_policy is not EgressPolicy.SHAREABLE
            or chunk.source_revision_id != revision.id
            or not isinstance(source, Source)
            or source.owner_id != owner_id
            or source.status is not Status.ACTIVE
            or source.egress_policy is not EgressPolicy.SHAREABLE
            or source.current_revision_id != revision.id
            or citation_metadata({"locator": source.locator, "title": source.title}) is None
            or evidence.locator != f"chars:{evidence.char_start}-{evidence.char_end}"
            or evidence.content_hash != chunk.text_hash
        ):
            return False
        edge_counts: dict[tuple[str, str, str], int] = {}
        for edge in edges:
            edge_counts[edge] = edge_counts.get(edge, 0) + 1
        expected = (
            (evidence.id, "EVIDENCE_FROM", chunk.id),
            (revision.id, "HAS_CHUNK", chunk.id),
            (source.id, "HAS_SOURCE_REVISION", revision.id),
            (source.id, "CURRENT_SOURCE_REVISION", revision.id),
        )
        return (
            all(edge_counts.get(edge) == 1 for edge in expected)
            and not any(edge[0] == evidence.id and edge[1] == "EVIDENCE_FROM" and edge[2] != chunk.id for edge in edges)
            and not any(edge[1] == "HAS_CHUNK" and edge[2] == chunk.id and edge[0] != revision.id for edge in edges)
            and not any(edge[0] == source.id and edge[1] == "CURRENT_SOURCE_REVISION" and edge[2] != revision.id for edge in edges)
        )

    def fetch_relation_assertion(self, node_id: str, *, owner_id: str) -> RelationPathStep:
        return self.relation_assertion_from_snapshot(self._writes.read_snapshot(), node_id, owner_id=owner_id)

    @classmethod
    def relation_assertion_from_snapshot(cls, snapshot: GraphReadSnapshot, node_id: str, *, owner_id: str) -> RelationPathStep:
        nodes = {node.id: node for node in snapshot.nodes}
        assertion = nodes.get(node_id)
        if not isinstance(assertion, RelationAssertion) or assertion.owner_id != owner_id:
            raise GraphReadNotFoundError("node was not found")
        adjacency: dict[str, list[tuple[str, RelationPathStep]]] = {}
        cls._add_formal_assertion_edges(
            adjacency, snapshot, nodes, owner_id, datetime.now(timezone.utc), monotonic(), 30_000,
        )
        for neighbors in adjacency.values():
            for _neighbor, step in neighbors:
                if step.relation_assertion_id == assertion.id and step.traversal_direction == "outgoing":
                    return step
        raise GraphReadNotFoundError("node was not found")

    @staticmethod
    def _visible(node: Any, owner_id: str) -> bool:
        if getattr(node, "owner_id", None) != owner_id:
            return False
        status = getattr(node, "status", None)
        value = status.value if isinstance(status, Enum) else status
        return value not in _NON_CURRENT

    @classmethod
    def _add_formal_assertion_edges(
        cls,
        adjacency: dict[str, list[tuple[str, RelationPathStep]]],
        snapshot: GraphReadSnapshot,
        node_by_id: Mapping[str, Any],
        owner_id: str,
        at: datetime,
        started: float,
        timeout_ms: int,
    ) -> None:
        assertions = {
            node.id: node for node in snapshot.nodes
            if isinstance(node, RelationAssertion) and node.owner_id == owner_id
        }
        edges = snapshot.structural_edges
        edge_labels = {edge.value for edge in RelationAssertionEdgeType}
        outgoing_lists: dict[str, list[tuple[str, str, str]]] = {assertion_id: [] for assertion_id in assertions}
        for edge in edges:
            if edge[0] in outgoing_lists and edge[1] in edge_labels:
                outgoing_lists[edge[0]].append(edge)
        outgoing = {assertion_id: tuple(values) for assertion_id, values in outgoing_lists.items()}
        successor_ids: dict[str, set[str]] = {}
        for assertion in assertions.values():
            if assertion.supersedes_id is not None:
                successor_ids.setdefault(assertion.supersedes_id, set()).add(assertion.id)
        for source_id, label, predecessor_id in edges:
            if label != RelationAssertionEdgeType.SUPERSEDES.value:
                continue
            successor = assertions.get(source_id)
            if successor is not None and predecessor_id in assertions:
                successor_ids.setdefault(predecessor_id, set()).add(successor.id)

        edge_counts: dict[tuple[str, str, str], int] = {}
        outgoing_targets: dict[tuple[str, str], set[str]] = {}
        incoming_sources: dict[tuple[str, str], set[str]] = {}
        for source_id, label, target_id in edges:
            edge = (source_id, label, target_id)
            edge_counts[edge] = edge_counts.get(edge, 0) + 1
            outgoing_targets.setdefault((source_id, label), set()).add(target_id)
            incoming_sources.setdefault((label, target_id), set()).add(source_id)

        latest_briefs = dict(snapshot.latest_idea_briefs)
        for assertion in assertions.values():
            cls._check_timeout(started, timeout_ms)
            # Any same-owner successor suppresses the predecessor, even when
            # the successor is rejected/expired or its two references disagree.
            if not cls._assertion_current(assertion, node_by_id, owner_id, at, successor_ids):
                continue
            if assertion.egress_policy is not EgressPolicy.SHAREABLE:
                continue
            if assertion.supersedes_id is not None and len(successor_ids.get(assertion.supersedes_id, ())) != 1:
                continue
            try:
                expected_edges = relation_assertion_structural_edges(assertion)
            except (DomainValidationError, TypeError, ValueError):
                continue
            actual_edges = outgoing.get(assertion.id, ())
            if len(actual_edges) != len(set(actual_edges)) or set(actual_edges) != set(expected_edges):
                continue
            source = cls._restored_current_idea_endpoint(node_by_id.get(assertion.source_id), owner_id, node_by_id)
            target = cls._restored_current_idea_endpoint(node_by_id.get(assertion.target_id), owner_id, node_by_id)
            if (
                not cls._current_endpoint(source, owner_id, node_by_id)
                or not cls._current_endpoint(target, owner_id, node_by_id)
                or getattr(source, "egress_policy", None) is not EgressPolicy.SHAREABLE
                or getattr(target, "egress_policy", None) is not EgressPolicy.SHAREABLE
            ):
                continue
            if getattr(source, "node_type", None) is not assertion.source_kind:
                continue
            if getattr(target, "node_type", None) is not assertion.target_kind:
                continue
            valid_brief_id, valid_section, support_brief = cls._assertion_brief_reference(
                assertion, source, target, latest_briefs, node_by_id, owner_id,
            )
            if valid_brief_id is False:
                continue
            support_quote = None
            support_quote_start = None
            support_quote_end = None
            if assertion.based_on_brief_quote_start is not None and support_brief is not None:
                if brief_support_locator_is_valid(
                    support_brief.report_markdown,
                    start=assertion.based_on_brief_quote_start,
                    end=assertion.based_on_brief_quote_end,
                    section_index=valid_section,
                ):
                    support_quote_start = assertion.based_on_brief_quote_start
                    support_quote_end = assertion.based_on_brief_quote_end
                    support_quote = project_brief_support_quote(
                        support_brief.report_markdown,
                        start=support_quote_start,
                        end=support_quote_end,
                        section_index=valid_section,
                    )
            valid_evidence = True
            for evidence_id in assertion.evidence_ids:
                evidence = node_by_id.get(evidence_id)
                if (
                    not isinstance(evidence, Evidence)
                    or evidence.owner_id != owner_id
                    or evidence.status is not Status.ACTIVE
                    or evidence.egress_policy is not EgressPolicy.SHAREABLE
                    or evidence.content_chunk_id is None
                    or evidence.source_revision_id is None
                    or evidence.claim_id is None
                    or evidence.material_id is not None
                    or bool(evidence.excerpt)
                ):
                    valid_evidence = False
                    break
                claim = node_by_id.get(evidence.claim_id)
                chunk = node_by_id.get(evidence.content_chunk_id)
                revision = node_by_id.get(evidence.source_revision_id)
                source_record = node_by_id.get(revision.source_id) if isinstance(revision, SourceRevision) else None
                if (
                    not isinstance(claim, Claim)
                    or claim.owner_id != owner_id
                    or claim.status is not Status.ACTIVE
                    or not isinstance(chunk, ContentChunk)
                    or chunk.owner_id != owner_id
                    or chunk.status is not Status.ACTIVE
                    or not isinstance(revision, SourceRevision)
                    or revision.owner_id != owner_id
                    or revision.status is not Status.ACTIVE
                    or chunk.source_revision_id != revision.id
                    or not isinstance(source_record, Source)
                    or source_record.owner_id != owner_id
                    or source_record.status is not Status.ACTIVE
                    or source_record.current_revision_id != revision.id
                    or evidence.locator != f"chars:{evidence.char_start}-{evidence.char_end}"
                    or evidence.content_hash != chunk.text_hash
                    or edge_counts.get((evidence.id, "EVIDENCE_FROM", chunk.id)) != 1
                    or edge_counts.get((revision.id, "HAS_CHUNK", chunk.id)) != 1
                    or edge_counts.get((source_record.id, "HAS_SOURCE_REVISION", revision.id)) != 1
                    or edge_counts.get((source_record.id, "CURRENT_SOURCE_REVISION", revision.id)) != 1
                    or any(
                        target_id != chunk.id
                        for target_id in outgoing_targets.get((evidence.id, "EVIDENCE_FROM"), ())
                    )
                    or any(
                        source_id != revision.id
                        for source_id in incoming_sources.get(("HAS_CHUNK", chunk.id), ())
                    )
                    or any(
                        target_id != revision.id
                        for target_id in outgoing_targets.get((source_record.id, "CURRENT_SOURCE_REVISION"), ())
                    )
                ):
                    valid_evidence = False
                    break
            if not valid_evidence:
                continue
            step = RelationPathStep(
                from_id=source.id,
                to_id=target.id,
                source_id=source.id,
                predicate=assertion.predicate.value,
                target_id=target.id,
                traversal_direction="outgoing",
                evidence_ids=tuple(assertion.evidence_ids),
                basis=assertion.basis.value,
                status=assertion.status.value,
                confidence=assertion.confidence,
                valid_from=assertion.valid_from.isoformat(),
                expires_at=assertion.expires_at.isoformat() if assertion.expires_at is not None else None,
                relation_assertion_id=assertion.id,
                based_on_brief_id=valid_brief_id,
                based_on_brief_section_index=valid_section,
                based_on_brief_revision=assertion.based_on_brief_revision,
                based_on_brief_quote_start=support_quote_start,
                based_on_brief_quote_end=support_quote_end,
                support_quote=support_quote,
            )
            adjacency.setdefault(source.id, []).append((target.id, step))
            adjacency.setdefault(target.id, []).append((source.id, replace(step, from_id=target.id, to_id=source.id, traversal_direction="incoming")))

    @staticmethod
    def _assertion_current(
        assertion: RelationAssertion,
        node_by_id: Mapping[str, Any],
        owner_id: str,
        at: datetime,
        successor_ids: Mapping[str, set[str]] | None = None,
    ) -> bool:
        if assertion.status not in {RelationshipStatus.PROPOSED, RelationshipStatus.INFERRED, RelationshipStatus.CONFIRMED}:
            return False
        if assertion.valid_from.tzinfo is None or (assertion.expires_at is not None and assertion.expires_at.tzinfo is None):
            return False
        if assertion.valid_from > at or (assertion.expires_at is not None and assertion.expires_at <= at):
            return False
        if successor_ids is not None:
            return not successor_ids.get(assertion.id)
        return not any(
            isinstance(candidate, RelationAssertion)
            and candidate.owner_id == owner_id
            and candidate.supersedes_id == assertion.id
            for candidate in node_by_id.values()
        )

    @classmethod
    def _current_endpoint(cls, node: Any, owner_id: str, node_by_id: Mapping[str, Any]) -> bool:
        if node is None or not cls._visible(node, owner_id):
            return False
        status = getattr(node, "status", None)
        status_value = status.value if isinstance(status, Enum) else status
        if status_value in {"failed"}:
            return False
        if isinstance(node, (Idea, Asset)):
            revision_type = type(node)
            root = node
            seen = {root.id}
            while root.supersedes_id is not None:
                parent = node_by_id.get(root.supersedes_id)
                if type(parent) is not revision_type or parent.owner_id != owner_id or parent.id in seen:
                    return False
                if root.revision != parent.revision + 1:
                    return False
                if isinstance(root, Asset) and (
                    root.kind is not parent.kind
                    or root.egress_policy is not parent.egress_policy
                    or root.details != parent.details
                ):
                    return False
                seen.add(parent.id)
                root = parent
            if isinstance(root, Asset) and root.revision != 1:
                return False
            seen = {root.id}
            current = root
            while True:
                children = [
                    candidate for candidate in node_by_id.values()
                    if isinstance(candidate, revision_type) and candidate.owner_id == owner_id and candidate.supersedes_id == current.id
                ]
                if len(children) > 1:
                    return False
                if not children:
                    return current.id == node.id
                child = children[0]
                if (
                    type(child) is not revision_type
                    or child.revision != current.revision + 1 or child.id in seen
                    or (isinstance(child, Asset) and (
                        child.kind is not current.kind
                        or child.egress_policy is not current.egress_policy
                        or child.details != current.details
                    ))
                ):
                    return False
                seen.add(child.id)
                current = child
        return not any(
            getattr(candidate, "owner_id", None) == owner_id
            and getattr(candidate, "supersedes_id", None) == getattr(node, "id", None)
            for candidate in node_by_id.values()
        )

    @classmethod
    def _restored_current_idea_endpoint(
        cls, node: Any, owner_id: str, node_by_id: Mapping[str, Any],
    ) -> Any | None:
        if not isinstance(node, (Idea, Asset)):
            return node
        if cls._current_endpoint(node, owner_id, node_by_id):
            return node
        if isinstance(node, Idea):
            return resolve_restored_idea_reference(node.id, cls._idea_chain(node, node_by_id))
        return resolve_restored_asset_reference(node.id, cls._asset_chain(node, node_by_id))

    @staticmethod
    def _idea_chain(idea: Idea, node_by_id: Mapping[str, Any]) -> tuple[Idea, ...]:
        chain = [idea]
        seen = {idea.id}
        while chain[-1].supersedes_id is not None:
            parent = node_by_id.get(chain[-1].supersedes_id)
            if not isinstance(parent, Idea) or parent.id in seen:
                return ()
            chain.append(parent)
            seen.add(parent.id)
        chain.reverse()
        current = chain[-1]
        while True:
            children = [
                candidate for candidate in node_by_id.values()
                if isinstance(candidate, Idea) and candidate.owner_id == idea.owner_id
                and candidate.supersedes_id == current.id
            ]
            if len(children) > 1:
                return ()
            if not children:
                break
            child = children[0]
            if child.id in seen or child.revision != current.revision + 1:
                return ()
            chain.append(child)
            seen.add(child.id)
            current = child
        return tuple(chain)

    @staticmethod
    def _asset_chain(asset: Asset, node_by_id: Mapping[str, Any]) -> tuple[Asset, ...]:
        chain = [asset]
        seen = {asset.id}
        while chain[-1].supersedes_id is not None:
            parent = node_by_id.get(chain[-1].supersedes_id)
            if not isinstance(parent, Asset) or not asset_revision_classification_valid(parent, chain[-1]) or parent.id in seen:
                return ()
            chain.append(parent)
            seen.add(parent.id)
        chain.reverse()
        current = chain[-1]
        while True:
            children = [
                candidate for candidate in node_by_id.values()
                if isinstance(candidate, Asset) and candidate.owner_id == asset.owner_id
                and candidate.supersedes_id == current.id
            ]
            if len(children) > 1:
                return ()
            if not children:
                break
            child = children[0]
            if child.id in seen or child.revision != current.revision + 1 or not asset_revision_classification_valid(current, child):
                return ()
            chain.append(child)
            seen.add(child.id)
            current = child
        return tuple(chain)

    @classmethod
    def _assertion_brief_reference(
        cls,
        assertion: RelationAssertion,
        source: Any,
        target: Any,
        latest_briefs: Mapping[str, Any],
        node_by_id: Mapping[str, Any],
        owner_id: str,
    ) -> tuple[str | None | bool, int | None, Any | None]:
        idea_ends = [node for node in (source, target) if isinstance(node, Idea)]
        if not idea_ends:
            return (
                (None, None, None)
                if assertion.based_on_brief_id is None and assertion.based_on_brief_section_index is None
                else (False, None, None)
            )
        if assertion.based_on_brief_id is None:
            return False, None, None
        primary = source if isinstance(source, Idea) else target
        root = primary
        seen = {root.id}
        while root.supersedes_id is not None:
            parent = node_by_id.get(root.supersedes_id)
            if not isinstance(parent, Idea) or parent.owner_id != owner_id or parent.id in seen:
                return False, None, None
            root = parent
            seen.add(root.id)
        latest = latest_briefs.get(root.id)
        if (
            latest is None or latest.owner_id != owner_id or latest.idea_lineage_root_id != root.id
            or latest.id != assertion.based_on_brief_id
            or latest.egress_policy != EgressPolicy.SHAREABLE.value
            or (
                assertion.based_on_brief_revision is not None
                and latest.revision != assertion.based_on_brief_revision
            )
            or resolve_restored_idea_reference(
                latest.based_on_idea_id, GraphReadService._idea_chain(primary, node_by_id),
            ) is not primary
        ):
            return False, None, None
        section_index = assertion.based_on_brief_section_index
        if section_index is None:
            if (
                assertion.basis is not RelationAssertionBasis.BRIEF_HYPOTHESIS
                or not (latest.report_markdown or "").strip()
            ):
                return False, None, None
            return latest.id, None, latest
        if type(section_index) is not int or not 0 <= section_index < len(latest.sections):
            return False, None, None
        section = latest.sections[section_index]
        if not brief_section_has_readable_body(latest, section_index): return False, None, None
        if not set(assertion.evidence_ids).issubset(section.evidence_ids):
            return False, None, None
        return latest.id, section_index, latest

    @staticmethod
    def _cursor(cursor: str | None) -> int:
        if cursor is None:
            return 0
        if not isinstance(cursor, str) or not cursor.isdigit():
            raise GraphReadError("cursor must be a non-negative decimal offset")
        return int(cursor)

    @staticmethod
    def _check_timeout(started: float, timeout_ms: int) -> None:
        if (monotonic() - started) * 1000 > timeout_ms:
            raise GraphReadTimeoutError("local graph search timed out; retry with a narrower query")
