"""Bounded owner-scoped relational snapshot in backup format 2."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .founder_graph_postgres_backup import BackupExportError, MAX_EXPORT_BYTES, MAX_FRAME_BYTES

# Primary keys, in export order. Only these fixed identifiers enter SQL.
TABLE_KEYS: dict[str, tuple[str, ...]] = {
    "record_versions": ("owner_id", "id"),
    "ideas": ("owner_id", "id"),
    "assets": ("owner_id", "id"),
    "reports": ("owner_id", "id"),
    "report_sections": ("owner_id", "report_id", "section_no"),
    "sources": ("owner_id", "id"),
    "source_versions": ("owner_id", "id"),
    "passages": ("owner_id", "id"),
    "claims": ("owner_id", "id"),
    "evidence": ("owner_id", "id"),
    "facets": ("owner_id", "id"),
    "section_claims": ("owner_id", "report_id", "section_no", "position"),
    "section_evidence": ("owner_id", "report_id", "section_no", "position"),
    "relations": ("owner_id", "id"),
    "relation_evidence": ("owner_id", "relation_id", "evidence_id"),
    "campaigns": ("owner_id", "id"),
    "campaign_states": ("owner_id", "campaign_id", "aggregate_revision"),
    "research_runs": ("owner_id", "id"),
    "run_evidence": ("owner_id", "run_id", "position"),
    "decisions": ("owner_id", "id"),
    "decision_refs": ("owner_id", "decision_id", "target_kind", "position"),
    "graph_jobs": ("owner_id", "job_id"),
    "events": ("owner_id", "event_id"),
    "record_shapes": ("owner_id", "id"),
    "core_section_shapes": ("owner_id", "report_id", "position"),
    "core_body_nulls": ("owner_id", "id"),
    "source_load_shapes": ("owner_id", "id"),
    "operation_property_keys": ("owner_id", "id", "kind"),
    "link_witnesses": ("owner_id", "witness_id"),
    "operation_shapes": ("owner_id", "id"),
    "cleanup_receipts": ("owner_id", "id"),
    "migration_map": ("owner_id", "source_table", "source_key"),
    "runtime_receipts": ("owner_id", "idempotency_key"),
    "write_journal": ("owner_id", "sequence"),
}


def _export_sql() -> str:
    branches = []
    for index, (table, keys) in enumerate(TABLE_KEYS.items()):
        order = ", ".join(
            f't."{key}" COLLATE "C"' if (table, key) == ("migration_map", "source_key")
            else f'(t."{key}")::text COLLATE "C"' for key in keys
        )
        branches.append(
            f"SELECT {index} AS table_order, row_number() OVER (ORDER BY {order}) AS record_order, "
            f"'{table}'::text AS table_name, to_jsonb(t) AS data "
            f"FROM nebula_graph.\"{table}\" t CROSS JOIN settings WHERE t.owner_id=%(owner_id)s"
        )
    union = "\n UNION ALL ".join(branches)
    return f"""
WITH settings AS MATERIALIZED (
  SELECT set_config('TimeZone','UTC',true), set_config('bytea_output','hex',true),
    set_config('DateStyle','ISO, YMD',true)
), records AS MATERIALIZED (
 {union}
), frames AS MATERIALIZED (
  SELECT table_order,record_order,json_build_object('type','record','table',table_name,'record',data)::text frame
  FROM records
), limits AS MATERIALIZED (
  SELECT count(*) n,coalesce(sum(octet_length(frame)+1),0) bytes,
    coalesce(max(octet_length(frame)),0) max_bytes FROM frames
), output AS (
  SELECT 0 frame_order,0 table_order,0::bigint record_order,
    json_build_object('type','header','format','nebula-backup-v2','owner_id',%(owner_id)s::text,
      'snapshot_started_at',transaction_timestamp())::text frame
  UNION ALL SELECT 1,table_order,record_order,frame FROM frames
)
SELECT frame_order,frame FROM output CROSS JOIN limits
WHERE n<=99998 AND bytes<=33554432 AND max_bytes<=262144
ORDER BY frame_order,table_order,record_order LIMIT %(row_limit)s
"""


EXPORT_SQL = _export_sql()


def export_snapshot(
    fetch_rows: Callable[[str, Mapping[str, Any]], Sequence[Mapping[str, Any]]], *, owner_id: str,
) -> bytes:
    """Read one PostgreSQL snapshot and append hashes of the exact UTF-8 lines."""
    if owner_id != "owner-mvp" or not callable(fetch_rows):
        raise BackupExportError("backup export is unavailable")
    try:
        rows = fetch_rows(EXPORT_SQL, {"owner_id": owner_id, "row_limit": 100_000})
        if not 1 <= len(rows) <= 99_999:
            raise ValueError
        parts = []
        total = 0
        counts = dict.fromkeys(TABLE_KEYS, 0)
        hashes = {table: hashlib.sha256() for table in TABLE_KEYS}
        digest = hashlib.sha256()
        for index, row in enumerate(rows):
            if type(row.get("frame_order")) is not int or row["frame_order"] != (0 if index == 0 else 1):
                raise ValueError
            frame = row["frame"].encode("utf-8")
            if not frame or len(frame) > MAX_FRAME_BYTES or b"\n" in frame or b"\r" in frame:
                raise ValueError
            obj = json.loads(frame)
            if index == 0:
                if obj.get("type") != "header" or obj.get("format") != "nebula-backup-v2" or obj.get("owner_id") != owner_id:
                    raise ValueError
            else:
                table = obj.get("table")
                record = obj.get("record")
                if obj.get("type") != "record" or table not in counts or not isinstance(record, dict) or record.get("owner_id") != owner_id:
                    raise ValueError
                counts[table] += 1
                hashes[table].update(frame + b"\n")
                digest.update(frame + b"\n")
            total += len(frame) + 1
            if total > MAX_EXPORT_BYTES:
                raise ValueError
            parts.append(frame + b"\n")
        trailer = json.dumps({"type": "trailer", "record_count": len(rows) - 1,
                              "table_counts": counts, "table_sha256": {k: h.hexdigest() for k, h in hashes.items()},
                              "records_sha256": digest.hexdigest()}, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        if len(trailer) > MAX_FRAME_BYTES or total + len(trailer) > MAX_EXPORT_BYTES:
            raise ValueError
        return b"".join(parts) + trailer
    except Exception:
        raise BackupExportError("backup export is unavailable") from None
