"""One bounded, owner-scoped NDJSON export from the caller's read snapshot.

PostgreSQL creates frames and hashes their exact UTF-8 bytes. Python does not
decode, reshape, or log the private records. Generated JSONB columns are omitted
because their original raw_line is retained exactly and regenerates them.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any


MAX_EXPORT_BYTES = 32 * 1024 * 1024
MAX_FRAME_BYTES = 256 * 1024
_MAX_FRAMES = 100_000

EXPORT_SQL = """
WITH records(table_order, record_order, revision_order, table_name, data) AS MATERIALIZED (
  SELECT 1, id, 0::bigint, 'import_chunks', to_jsonb(c)
    FROM nebula_graph.import_chunks c
  UNION ALL
  SELECT 2, element_id, 0, 'nodes', to_jsonb(n) - 'record'
    FROM nebula_graph.nodes n WHERE record->'properties'->>'owner_id'=%(owner_id)s
  UNION ALL
  SELECT 3, element_id, 0, 'runtime_nodes', to_jsonb(n)
    FROM nebula_graph.runtime_nodes n WHERE record->'properties'->>'owner_id'=%(owner_id)s
  UNION ALL
  SELECT 4, element_id, snapshot_sequence, 'aggregate_snapshots', to_jsonb(s)
    FROM nebula_graph.aggregate_snapshots s WHERE record->'properties'->>'owner_id'=%(owner_id)s
  UNION ALL
  SELECT 5, element_id, 0, 'relationships', to_jsonb(r) - 'record'
    FROM nebula_graph.relationships r
    WHERE EXISTS(SELECT 1 FROM nebula_graph.nodes n WHERE n.element_id=r.source_element_id
      AND n.record->'properties'->>'owner_id'=%(owner_id)s)
    AND EXISTS(SELECT 1 FROM nebula_graph.nodes n WHERE n.element_id=r.target_element_id
      AND n.record->'properties'->>'owner_id'=%(owner_id)s)
  UNION ALL
  SELECT 6, element_id, 0, 'runtime_relationships', to_jsonb(r)
    FROM nebula_graph.runtime_relationships r WHERE record->'properties'->>'owner_id'=%(owner_id)s
  UNION ALL
  SELECT 7, idempotency_key, 0, 'runtime_receipts', to_jsonb(r)
    FROM nebula_graph.runtime_receipts r WHERE owner_id=%(owner_id)s
  UNION ALL
  SELECT 8, kind || ':' || name, 0, 'schema_definitions', to_jsonb(s)
    FROM nebula_graph.schema_definitions s
), frames AS MATERIALIZED (
  SELECT table_order, record_order, revision_order, table_name,
    json_build_object('type','record','table',table_name,'record',data)::text AS frame
  FROM records
), frame_limits AS MATERIALIZED (
  SELECT count(*) AS n, coalesce(sum(octet_length(frame)+1),0) AS bytes,
    coalesce(max(octet_length(frame)),0) AS max_bytes FROM frames
), output AS (
  SELECT 0 AS frame_order, 0 AS table_order, ''::text AS record_order, 0::bigint AS revision_order,
    json_build_object('type','header','format','nebula-backup-v1','owner_id',%(owner_id)s,
      'snapshot_started_at',transaction_timestamp())::text AS frame
  UNION ALL
  SELECT 1, table_order, record_order, revision_order, frame FROM frames
  UNION ALL
  SELECT 2, 0, '', 0, json_build_object(
    'type','trailer', 'record_count',(SELECT count(*) FROM frames),
    'table_counts',coalesce((SELECT jsonb_object_agg(table_name,n) FROM
      (SELECT table_name,count(*) AS n FROM frames GROUP BY table_name) counts),'{}'::jsonb),
    'records_sha256',CASE WHEN (SELECT n<=99998 AND bytes<=33554432
      AND max_bytes<=262144 FROM frame_limits) THEN
      encode(sha256(convert_to(coalesce((SELECT string_agg(frame || chr(10),''
        ORDER BY table_order,record_order COLLATE "C",revision_order) FROM frames),''),'UTF8')),'hex')
      ELSE NULL END
  )::text
)
SELECT frame_order,frame FROM output
ORDER BY frame_order,table_order,record_order COLLATE "C",revision_order
LIMIT %(row_limit)s
"""


class BackupExportError(RuntimeError):
    """The export is unavailable; never include records in the error message."""


def export_snapshot(
    fetch_rows: Callable[[str, Mapping[str, Any]], Sequence[Mapping[str, Any]]],
    *, owner_id: str,
) -> bytes:
    """Return a bounded export; caller must use READ ONLY REPEATABLE READ.

    All eight collections are read by one SQL statement and therefore share one
    PostgreSQL snapshot. The export is materialized before it is returned so a
    database/size failure cannot produce a misleading complete response.
    """
    if owner_id != "owner-mvp" or not callable(fetch_rows):
        raise BackupExportError("backup export is unavailable")
    try:
        rows = fetch_rows(EXPORT_SQL, {"owner_id": owner_id, "row_limit": _MAX_FRAMES + 1})
        if not 2 <= len(rows) <= _MAX_FRAMES:
            raise BackupExportError("backup export is unavailable")
        parts = []
        total = 0
        for index, row in enumerate(rows):
            expected_order = 0 if index == 0 else 2 if index == len(rows) - 1 else 1
            if type(row.get("frame_order")) is not int or row["frame_order"] != expected_order or not isinstance(row.get("frame"), str):
                raise BackupExportError("backup export is unavailable")
            encoded = row["frame"].encode("utf-8")
            if not encoded or len(encoded) > MAX_FRAME_BYTES or b"\n" in encoded:
                raise BackupExportError("backup export is unavailable")
            total += len(encoded) + 1
            if total > MAX_EXPORT_BYTES:
                raise BackupExportError("backup export is unavailable")
            parts.append(encoded + b"\n")
        return b"".join(parts)
    except BackupExportError:
        raise
    except Exception:
        raise BackupExportError("backup export is unavailable") from None
