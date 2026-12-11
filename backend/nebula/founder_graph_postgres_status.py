"""Owner-bound persisted status projections; no inferred success or job changes."""
from __future__ import annotations

from .local_graph_processing import GraphProcessingReadError, JOB_STATES
from .local_overview import StoredOverviewNode


OVERVIEW_SQL = """SELECT p->>'id' id,p->>'owner_id' owner_id,p->>'node_type' node_type,
 p->>'status' status,p->'revision' revision,p->>'payload_json' payload_json
 FROM nebula_graph.read_nodes n CROSS JOIN LATERAL(SELECT n.record->'properties' p)x
 WHERE p->>'owner_id'=%(owner_id)s AND p->>'node_type'=ANY(%(node_types)s) ORDER BY id"""
JOB_COUNTS_SQL = """SELECT n.record->'properties'->>'state' state,count(*)::integer count
 FROM nebula_graph.read_nodes n WHERE (n.record->'labels') ? 'FounderGraphJob'
 AND n.record->'properties'->>'owner_id'=%(owner_id)s GROUP BY state"""


class PostgresStatusStore:
    """The caller supplies one read-only, repeatable-read database transaction."""

    def __init__(self, fetch_rows):
        if not callable(fetch_rows):
            raise TypeError("fetch_rows must be callable")
        self._fetch_rows = fetch_rows

    @staticmethod
    def _owner(owner_id):
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id is required")
        return owner_id

    def read_overview(self, owner_id):
        rows = self._fetch_rows(OVERVIEW_SQL, {
            "owner_id": self._owner(owner_id),
            "node_types": ["idea", "person", "asset", "report_version"],
        })
        return tuple(StoredOverviewNode(
            id=row.get("id"), owner_id=row.get("owner_id"), node_type=row.get("node_type"),
            status=row.get("status"), revision=row.get("revision", 0), payload_json=row.get("payload_json"),
        ) for row in rows)

    def read_counts(self, owner_id):
        rows = self._fetch_rows(JOB_COUNTS_SQL, {"owner_id": self._owner(owner_id)})
        counts = dict.fromkeys(JOB_STATES, 0)
        seen = set()
        for row in rows:
            state, value = row.get("state"), row.get("count")
            if state not in counts or state in seen or type(value) is not int or value < 0:
                raise GraphProcessingReadError("persisted job summary is invalid")
            seen.add(state)
            counts[state] = value
        return counts
