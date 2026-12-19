"""Candidate-first SQL for the owner-private relational read projection.

Only exact known adapter queries are replaced. The adapter still performs its
usual validation of payloads, ownership, lifecycle and disclosure.
"""
from __future__ import annotations

from . import founder_graph_postgres_read as legacy
from .founder_graph_postgres_admin_read import _EDGE_PAGE as _LEGACY_EDGE_PAGE


_HOME = """WITH candidates AS MATERIALIZED (
 SELECT v.owner_id,v.id FROM nebula_graph.record_versions v
 WHERE v.owner_id=%(owner_id)s AND v.kind=ANY(%(node_types)s)
   AND EXISTS (SELECT FROM nebula_graph.record_shapes s
     WHERE (s.owner_id,s.id)=(v.owner_id,v.id) AND 'node_type'=ANY(s.outer_keys)
       AND NOT s.null_node_type)
)
SELECT n.record->'properties'->>'id' id,n.record->'properties'->>'owner_id' owner_id,
 n.record->'properties'->>'node_type' node_type,n.record->'properties'->>'status' status,
 n.record->'properties'->>'payload_json' payload_json
FROM candidates c CROSS JOIN LATERAL (
 SELECT record FROM nebula_graph.typed_nodes n
 WHERE (n.owner_id,n.id)=(c.owner_id,c.id) OFFSET 0
) n ORDER BY id"""

_BRIEFS = """WITH candidates AS MATERIALIZED (
 SELECT v.owner_id,v.id,CASE WHEN 'idea_lineage_root_id'=ANY(s.outer_keys)
   THEN v.family_id END root_id,
   CASE WHEN s.outer_revision::text ~ '^[0-9]{1,9}$' THEN s.outer_revision END revision
 FROM nebula_graph.record_versions v JOIN nebula_graph.record_shapes s USING(owner_id,id,kind)
 WHERE v.owner_id=%(owner_id)s AND v.kind='idea_brief_version'
   AND 'IdeaBriefVersion'=ANY(s.labels)
 ORDER BY root_id,revision DESC LIMIT 501
)
SELECT n.record->'properties'->>'id' id,n.record->'properties'->>'owner_id' owner_id,
 n.record->'properties'->>'idea_lineage_root_id' root_id,c.revision,
 n.record->'properties'->>'supersedes_id' supersedes_id,
 n.record->'properties'->>'payload_json' payload_json
FROM candidates c CROSS JOIN LATERAL (
 SELECT record FROM nebula_graph.typed_nodes n
 WHERE (n.owner_id,n.id)=(c.owner_id,c.id) OFFSET 0
) n ORDER BY root_id,revision DESC"""

# The old adapter checks SUPERSEDES witnesses for assertions and the outer
# predecessor property for ideas/assets/persons. These are distinct contracts.
_SUCCESSOR = """(EXISTS (
 SELECT FROM nebula_graph.link_witnesses w
 JOIN nebula_graph.record_shapes s ON (s.owner_id,s.id)=(w.owner_id,w.from_id)
 WHERE w.owner_id=%(owner_id)s AND w.kind='SUPERSEDES' AND w.to_id=c.id
   AND NOT s.null_node_type AND 'node_type'=ANY(s.outer_keys)
   AND s.kind='relation_assertion'
) OR (c.kind=ANY(ARRAY['idea','asset','person']) AND EXISTS (
 SELECT FROM nebula_graph.record_versions v
 JOIN nebula_graph.record_shapes s USING(owner_id,id,kind)
 WHERE v.owner_id=c.owner_id AND v.prev_id=c.id
   AND 'supersedes_id'=ANY(s.outer_keys)
)))"""

_GRAPH_NODES = """WITH candidates AS MATERIALIZED (
 SELECT v.owner_id,v.id,v.kind,
   CASE WHEN s.outer_revision::text ~ '^[0-9]{1,9}$' THEN s.outer_revision END revision
 FROM nebula_graph.record_versions v JOIN nebula_graph.record_shapes s USING(owner_id,id,kind)
 WHERE v.owner_id=%(owner_id)s AND 'node_type'=ANY(s.outer_keys) AND NOT s.null_node_type
 UNION ALL
 SELECT s.owner_id,s.id,q.p->>'node_type' kind,
   CASE WHEN q.p->>'revision' ~ '^[0-9]{1,9}$' THEN (q.p->>'revision')::integer END
 FROM nebula_graph.operation_shapes s JOIN nebula_graph.operation_properties q USING(owner_id,id,kind)
 WHERE s.owner_id=%(owner_id)s AND q.p->>'node_type' IS NOT NULL
), selected AS MATERIALIZED (
 SELECT * FROM candidates ORDER BY CASE WHEN kind=ANY(%(visible_kinds)s) THEN 0 ELSE 1 END,id LIMIT 2501
)
SELECT n.record->'properties'->>'id' id,n.record->'properties'->>'owner_id' owner_id,
 n.record->'properties'->>'node_type' node_type,n.record->'properties'->>'status' status,
 n.record->'properties'->>'payload_json' payload_json,c.revision,
 n.record->'properties'->>'supersedes_id' supersedes_id,
 n.record->'properties'->>'egress_policy' egress_policy,
 """ + _SUCCESSOR + """ has_successor
FROM selected c CROSS JOIN LATERAL (
 SELECT record FROM nebula_graph.typed_nodes n
 WHERE (n.owner_id,n.id)=(c.owner_id,c.id) OFFSET 0
) n ORDER BY CASE WHEN c.kind=ANY(%(visible_kinds)s) THEN 0 ELSE 1 END,c.id"""

_GRAPH_EDGES = """SELECT w.from_id source,w.to_id target,w.kind relation,w.p->>'owner_id' relation_owner
FROM nebula_graph.link_projection w
WHERE w.owner_id=%(owner_id)s AND w.from_id=ANY(%(ids)s) AND w.to_id=ANY(%(ids)s)
ORDER BY source,target,relation LIMIT 1001"""

_FACET_NODES = """WITH candidates AS MATERIALIZED (
 SELECT v.owner_id,v.id,v.kind,
   CASE WHEN 'status'=ANY(s.outer_keys) THEN v.status END status,
   CASE WHEN 'egress_policy'=ANY(s.outer_keys) THEN v.egress_policy END egress_policy,
   CASE WHEN s.outer_revision::text ~ '^[0-9]{1,9}$' THEN s.outer_revision END revision
 FROM nebula_graph.record_versions v JOIN nebula_graph.record_shapes s USING(owner_id,id,kind)
 WHERE v.owner_id=%(owner_id)s AND 'node_type'=ANY(s.outer_keys) AND NOT s.null_node_type
 AND v.kind=ANY(ARRAY['facet','idea','asset','relation_assertion'])
 AND (v.kind=ANY(ARRAY['idea','asset'])
   OR ('status'=ANY(s.outer_keys) AND v.status <> ALL(%(non_current)s)))
)
SELECT c.id,c.owner_id,c.kind node_type,c.revision,c.status,c.egress_policy,
 n.record->'properties'->>'payload_json' payload_json,
 """ + _SUCCESSOR + """ has_successor
FROM candidates c CROSS JOIN LATERAL (
 SELECT record FROM nebula_graph.typed_nodes n
 WHERE (n.owner_id,n.id)=(c.owner_id,c.id) OFFSET 0
) n ORDER BY c.id"""


_EDGE_PAGE = """SELECT r.element_id AS edge_element_id,
       r.source_element_id,r.target_element_id,r.record::text AS edge_record,
       s.id source_id,s.owner_id source_owner_id,t.id target_id,t.owner_id target_owner_id
FROM nebula_graph.typed_relationships r
JOIN nebula_graph.record_shapes s ON (s.owner_id,s.element_id)=(r.owner_id,r.source_element_id)
JOIN nebula_graph.record_shapes t ON (t.owner_id,t.element_id)=(r.owner_id,r.target_element_id)
WHERE r.owner_id=%(owner_id)s AND r.element_id>%(after)s
  AND (r.record->'properties'->>'owner_id' IS NULL
       OR r.record->'properties'->>'owner_id'=%(owner_id)s)
ORDER BY r.element_id LIMIT %(limit)s"""


def relational_read_sql(sql: str) -> str:
    """Replace known home and graph queries; leave all other SQL untouched."""
    return {
        _LEGACY_EDGE_PAGE: _EDGE_PAGE,
        legacy._HOME: _HOME,
        legacy._BRIEFS: _BRIEFS,
        legacy._GRAPH_NODES: _GRAPH_NODES,
        legacy._GRAPH_EDGES: _GRAPH_EDGES,
        legacy._FACET_NODES: _FACET_NODES,
    }.get(sql, sql)
