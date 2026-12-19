"""Page the canonical shareable projection while the original graph is unchanged."""
from datetime import datetime
import json

from nebula.founder_graph_mcp import McpReadError
from nebula.graph_admin_audit import audit_page, safe_graph
from nebula.graph_admin_mcp import definitions, validate_input


# Bump when the rules for projecting, sorting or authorizing graph data change.
_VERSION = 2
_READ = """
SELECT g.generation, statement_timestamp(), a.projection->>'snapshot_id',
       a.projection->'summary', jsonb_array_length(items.collection),
       CASE WHEN a.owner_id IS NOT NULL THEN (
         SELECT coalesce(jsonb_agg(items.collection->i ORDER BY i), '[]'::jsonb)
         FROM generate_series(%(offset)s::int,
           least(jsonb_array_length(items.collection), %(offset)s::int + %(limit)s::int)-1) AS i
       ) END
FROM nebula_graph.search_source_generation g
LEFT JOIN nebula_graph.audit_projection a ON a.owner_id=g.owner_id
  AND a.generation=g.generation AND a.projection_version=%(version)s
  AND (a.valid_until IS NULL OR a.valid_until > statement_timestamp())
CROSS JOIN LATERAL (SELECT a.projection->'collections'->%(collection)s::text AS collection) items
WHERE g.owner_id=%(owner)s
"""
_PUBLISH = """
INSERT INTO nebula_graph.audit_projection(owner_id, generation, projection_version, valid_until, projection)
SELECT g.owner_id, g.generation, %(version)s, %(until)s::timestamptz, %(projection)s::jsonb
FROM nebula_graph.search_source_generation g
WHERE g.owner_id=%(owner)s AND g.generation=%(generation)s
  AND (%(until)s::timestamptz IS NULL OR %(until)s::timestamptz > statement_timestamp())
ON CONFLICT(owner_id) DO UPDATE SET generation=excluded.generation,
  projection_version=excluded.projection_version, valid_until=excluded.valid_until, projection=excluded.projection
WHERE nebula_graph.audit_projection.generation <= excluded.generation
"""


def _arguments(payload):
    schema = next(tool["inputSchema"] for tool in definitions() if tool["name"] == "audit_graph")
    validate_input(payload, schema)
    collection = payload.get("collection", "nodes")
    cursor = payload.get("cursor")
    offset, expected = 0, None
    if cursor is not None:
        parts = cursor.split(":")
        if (len(parts) != 3 or len(parts[0]) != 64 or parts[1] != collection
                or not parts[2].isascii() or not parts[2].isdigit() or len(parts[2]) > 9):
            raise ValueError("invalid audit cursor")
        expected, offset = parts[0], int(parts[2])
    return collection, payload.get("limit", 50), expected, offset


def _next_transition(start, payloads, legacy):
    transitions = []
    def collect(record, names):
        for name in names:
            value = record.get(name)
            if value is None:
                continue
            instant = datetime.fromisoformat(value)
            if instant > start:
                transitions.append(instant)
    for record in payloads.values():
        if record.get("node_type") == "relation_assertion":
            collect(record, ("valid_from", "expires_at"))
    for record in legacy:
        collect(record, ("expires_at",))
    return min(transitions, default=None)


async def read_page(env, payload, owner, database, make_ports):
    try:
        collection, limit, expected, offset = _arguments(payload)
        params = dict(owner=owner, version=_VERSION, collection=collection, limit=limit, offset=offset)
        async with database.cursor_transaction(env) as cursor:
            cursor.execute(_READ, params)
            generation, start, snapshot, summary, total, results = cursor.fetchone()
            if snapshot is not None:
                if (expected is not None and expected != snapshot) or offset > total:
                    raise ValueError("audit changed")
                end = offset + len(results)
                return dict(scope="current_shareable_graph", snapshot_id=snapshot, summary=summary,
                            collection=collection, total=total, results=results,
                            next_cursor=f"{snapshot}:{collection}:{end}" if end < total else None)
            writes, reader = make_ports(cursor, owner)
            graph, payloads, _ = safe_graph(writes, reader)
            result = audit_page(graph, **payload)
            until = _next_transition(start, payloads, writes.read_admin_legacy_relations())
        # Writes to the original graph fence even a simultaneous publication.
        # Only safe_graph's filtered response is materialized, never its internal payloads.
        async with database.cursor_transaction(env, write=True) as cursor:
            cursor.execute(_PUBLISH, dict(owner=owner, generation=generation, version=_VERSION,
                                          until=until, projection=json.dumps(graph, separators=(",", ":"))))
        return result
    except (TypeError, ValueError) as error:
        raise McpReadError("cleanup_unavailable", "対象・版・権限を確認し、監査を取り直してください。") from error
