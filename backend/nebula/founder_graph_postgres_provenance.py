"""Read one selected browser edge in the graph reader's owner-only transaction."""
from __future__ import annotations

from .founder_graph_neo4j_read import node_view_from_row
from .founder_graph_postgres_brief_read import PostgresGraphBriefReadService
from .founder_graph_postgres_read import PostgresGraphViewStore, _object
from .founder_graph_read import GraphReadError, GraphReadNotFoundError
from .local_graph_provenance import (
    GraphProvenanceNotFound, ProvenanceLifecycleRows, read_local_graph_provenance,
)
from .local_graph_view import MAX_GRAPH_ROWS, read_local_graph


class _SemanticRows:
    """Structural edges and citation joins do not participate in semantic edge selection."""

    def __init__(self, rows):
        self.rows = rows

    def read_nodes(self, owner_id):
        return self.rows

    def read_edges(self, owner_id, ids):
        return ()


class _ProvenanceStore:
    def __init__(self, rows, fetch_rows, owner_id):
        self.owner_id = owner_id
        self.rows = {row["id"]: row for row in rows}
        self.briefs = PostgresGraphBriefReadService(fetch_rows, owner_id=owner_id)
        self.current = None

    def fetch(self, node_id, *, owner_id):
        row = self.rows.get(node_id)
        if owner_id != self.owner_id or row is None or row["owner_id"] != owner_id:
            raise GraphProvenanceNotFound()
        payload = _object(row["payload_json"])
        if payload is None or payload.get("egress_policy") != "shareable" or row.get("egress_policy") != "shareable":
            raise GraphProvenanceNotFound()
        try:
            return node_view_from_row(row, owner_id=owner_id)
        except GraphReadError:
            raise GraphProvenanceNotFound() from None

    def has_successor(self, assertion_id, *, owner_id):
        return owner_id != self.owner_id or self.rows.get(assertion_id, {}).get("has_successor") is not False

    def resolve_lifecycle_references(self, references, *, owner_id):
        if owner_id != self.owner_id:
            raise GraphProvenanceNotFound()
        kinds = {kind for _, kind in references} & {"idea", "asset"}
        family = tuple(row for row in self.rows.values() if row["node_type"] in kinds)
        return ProvenanceLifecycleRows(family).resolve(dict(references), owner_id=owner_id)

    def get_brief(self, brief_id, *, owner_id):
        try:
            self.current = self.briefs.current_for_provenance(brief_id, owner_id=owner_id)
        except GraphReadNotFoundError:
            raise GraphProvenanceNotFound() from None
        return self.current

    def get_latest_brief(self, root_id, *, owner_id):
        if self.current is not None and self.current.owner_id == owner_id and self.current.idea_lineage_root_id == root_id:
            return self.current
        return None


def read_postgres_graph_provenance(fetch_rows, *, assertion_id: str, owner_id: str):
    rows = PostgresGraphViewStore(fetch_rows).read_nodes(owner_id)
    if len(rows) > MAX_GRAPH_ROWS:
        raise GraphProvenanceNotFound()
    graph = read_local_graph(_SemanticRows(rows), owner_id=owner_id)
    if not any(edge["id"] == assertion_id for edge in graph.get("semantic_edges", ())):
        raise GraphProvenanceNotFound()
    return read_local_graph_provenance(
        _ProvenanceStore(rows, fetch_rows, owner_id), assertion_id=assertion_id, owner_id=owner_id,
    )
