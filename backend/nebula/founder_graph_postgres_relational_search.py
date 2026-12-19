"""Selective relational equivalents for the bounded legacy read queries.

Only known queries are replaced. Candidate selection uses identity columns;
private payloads are projected after the candidate window has been selected.
"""
from __future__ import annotations

from .founder_graph_postgres_brief_read import _BRIEF_HISTORY
from .founder_graph_postgres_mcp_read import _FETCH_FAMILY, _FETCH_MANY_TARGETS
from .founder_graph_postgres_search import (
    _EXACT_TITLE_CANDIDATES, _EXACT_TITLE_JOIN,
    _READ_NODE_ROWS, _READ_NODE_FAMILIES, _READ_ASSERTION_FAMILIES, _READ_NEIGHBORHOOD_EDGES,
)
from .founder_graph_postgres_index import _INDEX_NODE_IDENTITY


# This CTE is inlined so owner/id and predecessor predicates reach the indexes.
_SHAPES = """shapes as not materialized (
  select s.owner_id,s.id,s.kind,s.element_id,s.outer_keys,s.null_node_type,v.prev_id,s.outer_revision
  from nebula_graph.record_shapes s join nebula_graph.record_versions v
    on (v.owner_id,v.id,v.kind)=(s.owner_id,s.id,s.kind)
  union all
  select s.owner_id,s.id,s.kind,s.element_id,array[]::text[],true,null::text,null::integer
  from nebula_graph.operation_shapes s
  union all
  select s.owner_id,s.id,'FounderGraphCleanupAudit',s.element_id,array[]::text[],true,null::text,null::integer
  from nebula_graph.cleanup_receipts s
)"""

_HYDRATE = """cross join lateral (
  select n.record from nebula_graph.typed_nodes n
  where n.owner_id=s.owner_id and n.id=s.id and n.kind=s.kind and n.element_id=s.element_id
  offset 0
) n"""

# Keep the canonical title comparison and lexical candidate limit intact.
# Joining the full typed view by element alone can reconstruct every record
# before matching even one title. Bind all four keys to each candidate first.
_EXACT_TITLE = _EXACT_TITLE_CANDIDATES.replace(_EXACT_TITLE_JOIN, """cross join lateral (
    select n.record from nebula_graph.typed_nodes n
    where n.owner_id=d.owner_id and n.id=d.node_id and n.kind=d.node_type
      and n.element_id=d.element_id
    offset 0
  ) current""")


_FETCH_ONE = f"""
with recursive {_SHAPES}, target as materialized (
  select * from shapes where owner_id=%(owner_id)s and id=%(node_id)s
  order by element_id limit 2
), family(owner_id,id,kind,element_id,outer_keys,null_node_type,prev_id,path,depth) as (
  select owner_id,id,kind,element_id,outer_keys,null_node_type,prev_id,array[element_id],0 from target
  union all
  select s.owner_id,s.id,s.kind,s.element_id,s.outer_keys,s.null_node_type,s.prev_id,
    f.path || s.element_id,f.depth+1
  from family f join shapes s on s.owner_id=f.owner_id and s.kind=f.kind
    and (( 'supersedes_id'=any(f.outer_keys) and s.id=f.prev_id)
      or ('supersedes_id'=any(s.outer_keys) and s.prev_id=f.id))
  where f.depth<%(max_depth)s and f.kind in ('idea','asset','person')
    and 'node_type'=any(f.outer_keys) and not f.null_node_type
    and 'node_type'=any(s.outer_keys) and not s.null_node_type
    and not s.element_id=any(f.path)
)
select s.element_id,n.record->'labels' as labels,
  n.record->'properties'->>'id' as id,n.record->'properties'->>'owner_id' as owner_id,
  n.record->'properties'->>'node_type' as node_type,n.record->'properties'->>'status' as status,
  case when n.record->'properties'->>'revision' ~ '^[0-9]{{1,9}}$'
    then (n.record->'properties'->>'revision')::integer end as revision,
  n.record->'properties'->>'supersedes_id' as supersedes_id,
  n.record->'properties'->>'egress_policy' as egress_policy,
  n.record->'properties'->>'payload_json' as payload_json,s.depth
from family s {_HYDRATE}
limit %(row_limit)s
"""

_FETCH_MANY = f"""
with {_SHAPES}, requested as (
  select distinct seed_id from unnest(%(node_ids)s::text[]) input(seed_id)
), targets as materialized (
  select requested.seed_id,s.* from requested cross join lateral (
    select * from shapes where owner_id=%(owner_id)s and id=requested.seed_id
    order by element_id limit %(target_limit)s
  ) s
)
select s.seed_id,s.element_id,n.record->'labels' as labels,
  n.record->'properties'->>'id' as id,n.record->'properties'->>'owner_id' as owner_id,
  n.record->'properties'->>'node_type' as node_type,n.record->'properties'->>'status' as status,
  case when n.record->'properties'->>'revision' ~ '^[0-9]{{1,9}}$'
    then (n.record->'properties'->>'revision')::integer end as revision,
  n.record->'properties'->>'supersedes_id' as supersedes_id,
  n.record->'properties'->>'egress_policy' as egress_policy,
  n.record->'properties'->>'payload_json' as payload_json,0 as depth
from targets s {_HYDRATE}
order by s.seed_id,s.element_id
"""

_NODE_ROWS = f"""
with {_SHAPES}, target as materialized (
  select * from shapes where owner_id=%(owner_id)s and id=any(%(node_ids)s::text[])
  order by id,element_id limit %(row_limit)s
)
select s.element_id,n.record from target s {_HYDRATE}
order by s.id,s.element_id limit %(row_limit)s
"""

_NODE_FAMILIES = f"""
with recursive {_SHAPES}, target as materialized (
  select distinct element_id,id,owner_id,kind,outer_keys,null_node_type,prev_id,outer_revision
  from shapes where owner_id=%(owner_id)s and id=any(%(node_ids)s::text[])
    and kind in ('idea','asset','person') and 'node_type'=any(outer_keys) and not null_node_type
  order by element_id limit %(row_limit)s
), family as (
  select * from target
  union
  select s.element_id,s.id,s.owner_id,s.kind,s.outer_keys,s.null_node_type,s.prev_id,s.outer_revision
  from family f join shapes s on s.owner_id=f.owner_id and s.kind=f.kind
    and (s.id=f.prev_id and 'supersedes_id'=any(f.outer_keys)
      or s.prev_id=f.id and 'supersedes_id'=any(s.outer_keys))
  where 'node_type'=any(s.outer_keys) and not s.null_node_type
), bounded as materialized (select * from family limit %(row_limit)s)
select s.element_id,n.record,0 as depth from bounded s {_HYDRATE}
order by s.element_id limit %(row_limit)s
"""

_ASSERTIONS = f"""
with {_SHAPES}, target as materialized (
  select s.*,v.family_id from shapes s join nebula_graph.record_versions v
    on (v.owner_id,v.id)=(s.owner_id,s.id)
  where s.owner_id=%(owner_id)s and s.kind='relation_assertion'
    and 'node_type'=any(s.outer_keys) and not s.null_node_type
    and 'assertion_family_id'=any(s.outer_keys) and v.family_id=any(%(family_ids)s::text[])
  order by v.family_id,case when 'revision'=any(s.outer_keys) then s.outer_revision::text end,s.element_id
  limit %(row_limit)s
)
select s.element_id,n.record from target s {_HYDRATE}
order by s.family_id,case when 'revision'=any(s.outer_keys) then s.outer_revision::text end,s.element_id
"""

_IDENTITY = f"""
with {_SHAPES}
select element_id,id as node_id,owner_id,
  case when 'node_type'=any(outer_keys) and not null_node_type then kind end as node_type
from shapes where owner_id=%(owner_id)s and id=%(node_id)s
order by element_id limit 2
"""

# Select only this owner's report history before rebuilding the payloads.
_HISTORY = f"""
with history as materialized (
  select s.owner_id,s.id,s.kind,s.element_id,
    case when s.outer_revision::text ~ '^[0-9]{{1,9}}$' then s.outer_revision end as revision
  from nebula_graph.record_shapes s join nebula_graph.record_versions v using(owner_id,id,kind)
  where s.owner_id=%(owner_id)s and s.kind='idea_brief_version' and v.family_id=%(root_id)s
    and 'idea_lineage_root_id'=any(s.outer_keys) and 'IdeaBriefVersion'=any(s.labels)
  order by revision nulls first,s.id limit %(row_limit)s
)
select s.id,s.owner_id,n.record->'properties'->>'node_type' as node_type,s.revision,
  n.record->'properties'->>'idea_lineage_root_id' as idea_lineage_root_id,
  n.record->'properties'->>'supersedes_id' as supersedes_id,
  n.record->'properties'->>'payload_json' as payload_json
from history s {_HYDRATE}
order by s.revision nulls first,s.id
"""

# Select the bounded edges first. A hub must only be reconstructed once,
# even when many incoming and outgoing links touch it. Keep malformed
# edges visible to the decoder so they cannot silently lose an endpoint.
_NEIGHBORS = f"""
with {_SHAPES}, targets as materialized (
  select id from shapes where owner_id=%(owner_id)s and id=any(%(node_ids)s::text[])
), candidates as materialized (
  select w.element_id from nebula_graph.link_witnesses w join targets t on t.id=w.from_id
  where w.owner_id=%(owner_id)s and w.kind=any(%(edge_types)s::text[]) and w.element_id is not null
  union
  select w.element_id from nebula_graph.link_witnesses w join targets t on t.id=w.to_id
  where w.owner_id=%(owner_id)s and w.kind=any(%(edge_types)s::text[]) and w.element_id is not null
), selected as materialized (
  select e.element_id,e.source_element_id,e.target_element_id,e.record
  from candidates c join nebula_graph.typed_relationships e
    on e.owner_id=%(owner_id)s and e.element_id=c.element_id
  order by e.element_id limit %(row_limit)s
), touched as materialized (
  select source_element_id as element_id from selected
  union select target_element_id from selected
), endpoints as materialized (
  select s.element_id,n.record
  from touched t join nebula_graph.record_shapes s
    on s.owner_id=%(owner_id)s and s.element_id=t.element_id
  {_HYDRATE}
)
select e.element_id as edge_element_id,e.source_element_id,e.target_element_id,e.record as edge_record,
  a.record as source_record,b.record as target_record
from selected e
left join endpoints a on a.element_id=e.source_element_id
left join endpoints b on b.element_id=e.target_element_id
order by e.element_id
"""


def _typed_names(sql: str) -> str:
    return (sql.replace("nebula_graph.base_nodes", "nebula_graph.typed_nodes")
            .replace("nebula_graph.read_nodes", "nebula_graph.typed_nodes")
            .replace("nebula_graph.read_relationships", "nebula_graph.typed_relationships"))


_REPLACEMENTS = {
    variant: replacement
    for original, replacement in (
        (_FETCH_FAMILY, _FETCH_ONE), (_FETCH_MANY_TARGETS, _FETCH_MANY),
        (_READ_NODE_ROWS, _NODE_ROWS), (_READ_NODE_FAMILIES, _NODE_FAMILIES),
        (_READ_ASSERTION_FAMILIES, _ASSERTIONS), (_READ_NEIGHBORHOOD_EDGES, _NEIGHBORS),
        (_EXACT_TITLE_CANDIDATES, _EXACT_TITLE),
        (_INDEX_NODE_IDENTITY, _IDENTITY), (_BRIEF_HISTORY, _HISTORY),
    )
    for variant in (original, _typed_names(original))
}


def relational_search_sql(sql: str) -> str:
    """Rewrite only exact known read statements; leave other SQL untouched."""
    return _REPLACEMENTS.get(sql, sql)
