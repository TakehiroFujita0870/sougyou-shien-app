#!/usr/bin/env python3
"""Offline restore into an explicitly labeled, local PostgreSQL 17 container."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Any, Iterable


OWNER = "owner-mvp"
FORMAT = "nebula-backup-v1"
MAX_BYTES = 32 * 1024 * 1024
MAX_LINE = 256 * 1024
MAX_RECORDS = 100_000
TABLES = (
    "import_chunks", "nodes", "runtime_nodes", "aggregate_snapshots",
    "relationships", "runtime_relationships", "runtime_receipts", "schema_definitions",
)
TABLE_SET = frozenset(TABLES)
FIELDS = {
    "import_chunks": {"id", "kind", "content_hash", "bytes", "records", "applied"},
    "nodes": {"element_id", "import_chunk_id", "raw_line"},
    "runtime_nodes": {"element_id", "record", "created_at"},
    "aggregate_snapshots": {"element_id", "snapshot_sequence", "record", "created_at"},
    "relationships": {"element_id", "import_chunk_id", "source_element_id", "target_element_id", "raw_line"},
    "runtime_relationships": {"element_id", "record", "created_at"},
    "runtime_receipts": {"owner_id", "idempotency_key", "operation", "fingerprint", "receipt", "created_at"},
    "schema_definitions": {"kind", "name", "import_chunk_id", "raw_line"},
}


class RestoreError(RuntimeError):
    """Sanitized error with no record, URL, or database details."""


def _fail(code: str = "invalid_backup") -> None:
    raise RestoreError(code)


def _pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            _fail()
        result[key] = value
    return result


def _constant(_value: str) -> None:
    _fail()


def _json(raw: bytes | str) -> Any:
    try:
        text = raw.decode("utf-8", "strict") if isinstance(raw, bytes) else raw
        return json.loads(text, object_pairs_hook=_pairs, parse_constant=_constant, parse_float=Decimal)
    except RestoreError:
        raise
    except Exception:
        _fail()


def _obj(value: Any) -> dict[str, Any]:
    if type(value) is not dict:
        _fail()
    return value


def _string(value: Any, *, limit: int = 1_000_000) -> str:
    if type(value) is not str or not value or len(value.encode("utf-8")) > limit:
        _fail()
    return value


def _time(value: Any) -> str:
    text = _string(value, limit=128)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        _fail()
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        _fail()
    return text


def _lines(frames: Iterable[bytes | str]) -> Iterable[bytes]:
    total = count = 0
    for frame in frames:
        if isinstance(frame, str):
            try:
                raw = frame.encode("utf-8", "strict")
            except UnicodeError:
                _fail()
        elif isinstance(frame, bytes):
            raw = frame
        else:
            _fail()
        total += len(raw)
        count += 1
        if total > MAX_BYTES or count > MAX_RECORDS + 2 or not raw.endswith(b"\n"):
            _fail()
        line = raw[:-1]
        if not line or b"\n" in line or b"\r" in line or len(line) > MAX_LINE:
            _fail()
        yield line


def _raw_line(value: Any) -> dict[str, Any]:
    raw = _string(value, limit=MAX_LINE)
    encoded = raw.encode("utf-8")
    if b"\n" in encoded or b"\r" in encoded:
        _fail()
    return _obj(_json(encoded))


def _node(record: Any, element_id: str, *, check_id: bool) -> dict[str, Any]:
    value = _obj(record)
    props = _obj(value.get("properties"))
    labels = value.get("labels")
    if (value.get("record_type") != "node" or value.get("element_id") != element_id
        or type(labels) is not list or any(type(label) is not str for label in labels)
        or props.get("owner_id") != OWNER):
        _fail()
    if check_id and (type(props.get("id")) is not str or not props["id"]):
        _fail()
    return value


def _edge(record: Any, element_id: str, *, require_owner: bool) -> dict[str, Any]:
    value = _obj(record)
    props = _obj(value.get("properties"))
    if (value.get("record_type") != "relationship" or value.get("element_id") != element_id
        or not isinstance(value.get("type"), str) or not value["type"]
        or not isinstance(value.get("start_node_element_id"), str) or not value["start_node_element_id"]
        or not isinstance(value.get("end_node_element_id"), str) or not value["end_node_element_id"]):
        _fail()
    if require_owner and (props.get("owner_id") != OWNER or not isinstance(props.get("id"), str) or not props["id"]):
        _fail()
    if "owner_id" in props and props["owner_id"] != OWNER:
        _fail()
    return value


def _check_row(table: str, row: Any) -> dict[str, Any]:
    value = _obj(row)
    if set(value) != FIELDS[table]:
        _fail()
    if table == "nodes":
        element = _string(value["element_id"], limit=512)
        _string(value["import_chunk_id"], limit=256)
        raw = _raw_line(value["raw_line"])
        _node(raw, element, check_id=False)
    elif table == "relationships":
        element = _string(value["element_id"], limit=512)
        _string(value["import_chunk_id"], limit=256)
        for field in ("source_element_id", "target_element_id"):
            _string(value[field], limit=512)
        raw = _edge(_raw_line(value["raw_line"]), element, require_owner=False)
        if (raw["start_node_element_id"] != value["source_element_id"]
            or raw["end_node_element_id"] != value["target_element_id"]):
            _fail()
    elif table in {"runtime_nodes", "aggregate_snapshots"}:
        element = _string(value["element_id"], limit=512)
        _node(value["record"], element, check_id=True)
        _time(value["created_at"])
        if table == "aggregate_snapshots" and (type(value["snapshot_sequence"]) is not int or value["snapshot_sequence"] < 1):
            _fail()
    elif table == "runtime_relationships":
        element = _string(value["element_id"], limit=512)
        _edge(value["record"], element, require_owner=True)
        _time(value["created_at"])
    elif table == "runtime_receipts":
        if value["owner_id"] != OWNER:
            _fail()
        _string(value["idempotency_key"], limit=256)
        _string(value["operation"], limit=128)
        if not re.fullmatch(r"[a-f0-9]{64}", _string(value["fingerprint"], limit=64)):
            _fail()
        _obj(value["receipt"])
        _time(value["created_at"])
    elif table == "schema_definitions":
        _string(value["name"], limit=512)
        if value["kind"] not in {"indexes", "constraints"}:
            _fail()
        _string(value["import_chunk_id"], limit=256)
        if _raw_line(value["raw_line"]).get("name") != value["name"]:
            _fail()
    elif table == "import_chunks":
        if (value["kind"] not in {"nodes", "relationships", "indexes", "constraints"}
            or not re.fullmatch(re.escape(value["kind"]) + r"-[0-9]+", _string(value["id"]))
            or not re.fullmatch(r"[a-f0-9]{64}", _string(value["content_hash"], limit=64))
            or type(value["bytes"]) is not int or type(value["records"]) is not int
            or type(value["applied"]) is not bool):
            _fail()
    return value


def _validate_graph(records: dict[str, list[dict[str, Any]]]) -> None:
    nodes: dict[str, dict[str, Any]] = {}
    for row in records["nodes"]:
        raw = _raw_line(row["raw_line"])
        if row["element_id"] in nodes:
            _fail()
        nodes[row["element_id"]] = raw
    for row in records["runtime_nodes"]:
        if row["element_id"] in nodes:
            _fail()
        nodes[row["element_id"]] = row["record"]
    for row in records["relationships"]:
        for field in ("source_element_id", "target_element_id"):
            endpoint = nodes.get(row[field])
            if endpoint is None or _obj(endpoint.get("properties")).get("owner_id") != OWNER:
                _fail()
    for row in records["runtime_relationships"]:
        edge = row["record"]
        if edge["start_node_element_id"] not in nodes or edge["end_node_element_id"] not in nodes:
            _fail()


def _validated(frames: Iterable[bytes | str]) -> tuple[dict[str, list[dict[str, Any]]], int]:
    records = {table: [] for table in TABLES}
    counts: Counter[str] = Counter()
    digest = hashlib.sha256()
    stage = 0
    trailer: dict[str, Any] | None = None
    frame_count = 0
    for line in _lines(frames):
        frame_count += 1
        frame = _obj(_json(line))
        if stage == 0:
            if (set(frame) != {"type", "format", "owner_id", "snapshot_started_at"}
                or frame["type"] != "header" or frame["format"] != FORMAT or frame["owner_id"] != OWNER):
                _fail()
            _time(frame["snapshot_started_at"])
            stage = 1
        elif stage == 1 and frame.get("type") == "record":
            if set(frame) != {"type", "table", "record"}:
                _fail()
            table = frame["table"]
            if type(table) is not str or table not in TABLE_SET or sum(counts.values()) >= MAX_RECORDS:
                _fail()
            records[table].append(_check_row(table, frame["record"]))
            counts[table] += 1
            digest.update(line + b"\n")
        elif stage == 1 and frame.get("type") == "trailer":
            if set(frame) != {"type", "record_count", "table_counts", "records_sha256"}:
                _fail()
            trailer = frame
            stage = 2
        else:
            _fail()
    total = sum(counts.values())
    if (stage != 2 or trailer is None or frame_count < 2
        or type(trailer["record_count"]) is not int or trailer["record_count"] != total
        or type(trailer["records_sha256"]) is not str
        or not re.fullmatch(r"[a-f0-9]{64}", trailer["records_sha256"])
        or digest.hexdigest() != trailer["records_sha256"]):
        _fail()
    declared = _obj(trailer["table_counts"])
    if any(table not in TABLE_SET or type(count) is not int or count < 0 for table, count in declared.items()):
        _fail()
    if {table: count for table, count in counts.items()} != declared:
        _fail()
    _validate_graph(records)
    return records, total


def _json_text(value: Any) -> str:
    if value is None:
        return "null"
    if type(value) is bool:
        return "true" if value else "false"
    if type(value) is int:
        return str(value)
    if isinstance(value, Decimal):
        if not value.is_finite():
            _fail()
        return str(value)
    if type(value) is str:
        return json.dumps(value, ensure_ascii=False)
    if type(value) is list:
        return "[" + ",".join(_json_text(item) for item in value) + "]"
    if type(value) is dict and all(type(key) is str for key in value):
        return "{" + ",".join(json.dumps(k, ensure_ascii=False) + ":" + _json_text(v) for k, v in value.items()) + "}"
    _fail()


INSERTS = {
    "import_chunks": ("INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records,applied) VALUES (%s,%s,%s,%s,%s,%s)", lambda r: (r["id"],r["kind"],r["content_hash"],r["bytes"],r["records"],r["applied"])),
    "nodes": ("INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line) VALUES (%s,%s,%s)", lambda r: (r["element_id"],r["import_chunk_id"],r["raw_line"])),
    "runtime_nodes": ("INSERT INTO nebula_graph.runtime_nodes(element_id,record,created_at) VALUES (%s,%s::jsonb,%s)", lambda r: (r["element_id"],_json_text(r["record"]),r["created_at"])),
    "aggregate_snapshots": ("INSERT INTO nebula_graph.aggregate_snapshots(element_id,snapshot_sequence,record,created_at) VALUES (%s,%s,%s::jsonb,%s)", lambda r: (r["element_id"],r["snapshot_sequence"],_json_text(r["record"]),r["created_at"])),
    "relationships": ("INSERT INTO nebula_graph.relationships(element_id,import_chunk_id,source_element_id,target_element_id,raw_line) VALUES (%s,%s,%s,%s,%s)", lambda r: (r["element_id"],r["import_chunk_id"],r["source_element_id"],r["target_element_id"],r["raw_line"])),
    "runtime_relationships": ("INSERT INTO nebula_graph.runtime_relationships(element_id,record,created_at) VALUES (%s,%s::jsonb,%s)", lambda r: (r["element_id"],_json_text(r["record"]),r["created_at"])),
    "runtime_receipts": ("INSERT INTO nebula_graph.runtime_receipts(owner_id,idempotency_key,operation,fingerprint,receipt,created_at) VALUES (%s,%s,%s,%s,%s::jsonb,%s)", lambda r: (r["owner_id"],r["idempotency_key"],r["operation"],r["fingerprint"],_json_text(r["receipt"]),r["created_at"])),
    "schema_definitions": ("INSERT INTO nebula_graph.schema_definitions(kind,name,import_chunk_id,raw_line) VALUES (%s,%s,%s,%s)", lambda r: (r["kind"],r["name"],r["import_chunk_id"],r["raw_line"])),
}
LOCK_SQL = "LOCK TABLE nebula_graph.import_chunks,nebula_graph.nodes,nebula_graph.relationships,nebula_graph.schema_definitions,nebula_graph.runtime_nodes,nebula_graph.runtime_relationships,nebula_graph.aggregate_snapshots,nebula_graph.runtime_receipts IN ACCESS EXCLUSIVE MODE"
EMPTY_SQL = "SELECT EXISTS(SELECT 1 FROM nebula_graph.import_chunks),EXISTS(SELECT 1 FROM nebula_graph.nodes),EXISTS(SELECT 1 FROM nebula_graph.relationships),EXISTS(SELECT 1 FROM nebula_graph.schema_definitions),EXISTS(SELECT 1 FROM nebula_graph.runtime_nodes),EXISTS(SELECT 1 FROM nebula_graph.runtime_relationships),EXISTS(SELECT 1 FROM nebula_graph.aggregate_snapshots),EXISTS(SELECT 1 FROM nebula_graph.runtime_receipts)"
COUNT_SQL = "SELECT (SELECT count(*) FROM nebula_graph.import_chunks),(SELECT count(*) FROM nebula_graph.nodes),(SELECT count(*) FROM nebula_graph.runtime_nodes),(SELECT count(*) FROM nebula_graph.aggregate_snapshots),(SELECT count(*) FROM nebula_graph.relationships),(SELECT count(*) FROM nebula_graph.runtime_relationships),(SELECT count(*) FROM nebula_graph.runtime_receipts),(SELECT count(*) FROM nebula_graph.schema_definitions)"


def restore_snapshot(cursor: Any, frames: Iterable[bytes | str]) -> dict[str, Any]:
    """Validate a complete NDJSON stream, then insert in the caller's transaction.

    `frames` yields UTF-8 lines including LF. This function never commits; the
    caller must rollback on any error.
    """
    records, total = _validated(frames)
    cursor.execute(LOCK_SQL)
    cursor.execute(EMPTY_SQL)
    existing = cursor.fetchone()
    if existing is None or any(existing):
        _fail("restore_target_not_empty")
    try:
        _insert_table(cursor, "import_chunks", records)
        cursor.execute("SET ROLE nebula_graph_importer")
        for table in ("nodes", "relationships", "schema_definitions"):
            _insert_table(cursor, table, records)
        cursor.execute("RESET ROLE")
        cursor.execute("SET ROLE nebula_graph_writer")
        for table in ("runtime_nodes", "runtime_relationships", "aggregate_snapshots", "runtime_receipts"):
            _insert_table(cursor, table, records)
        cursor.execute("RESET ROLE")
        cursor.execute(COUNT_SQL)
        actual = cursor.fetchone()
        expected = tuple(len(records[table]) for table in TABLES)
        if actual is None or tuple(actual) != expected:
            _fail("restore_count_mismatch")
    except RestoreError:
        raise
    except Exception:
        raise RestoreError("restore_failed") from None
    return {"record_count": total, "table_counts": {t: len(records[t]) for t in TABLES if records[t]}}


def _insert_table(cursor: Any, table: str, records: dict[str, list[dict[str, Any]]]) -> None:
    rows = records[table]
    if table == "aggregate_snapshots":
        rows = sorted(rows, key=lambda r: (r["element_id"], r["snapshot_sequence"]))
    if rows:
        statement, values = INSERTS[table]
        cursor.executemany(statement, [values(row) for row in rows])


def _docker(args: list[str]) -> str:
    cli = os.environ.get("NEBULA_DOCKER_CLI", "docker")
    try:
        result = subprocess.run([cli, *args], capture_output=True, text=True, timeout=20, check=False)
    except Exception:
        _fail("restore_target_unavailable")
    if result.returncode:
        _fail("restore_target_unavailable")
    return result.stdout.strip()


def _container_port(container: str) -> int:
    if os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT"):
        _fail("restore_target_unavailable")
    context = _docker(["context", "show"])
    endpoint = _docker(["context", "inspect", context, "--format", '{{(index .Endpoints "docker").Host}}'])
    local_npipe = re.fullmatch(r"npipe:/{4}\./pipe/[A-Za-z0-9_.-]+", endpoint)
    if not endpoint.startswith("unix://") and local_npipe is None:
        _fail("restore_target_unavailable")
    metadata = _docker(["inspect", "--format", '{{.State.Running}}|{{index .Config.Labels "nebula.purpose"}}|{{.Config.Image}}', container]).split("|")
    if len(metadata) != 3 or metadata[0] != "true" or metadata[1] != "backup-restore":
        _fail("restore_target_unavailable")
    image = metadata[2]
    if not image.startswith("postgres:") or image.split(":", 1)[1].split("-", 1)[0] != "17":
        _fail("restore_target_unavailable")
    mappings = _docker(["port", container, "5432/tcp"]).splitlines()
    match = re.fullmatch(r"127\.0\.0\.1:([0-9]{1,5})", mappings[0]) if len(mappings) == 1 else None
    if not match or not 1 <= int(match.group(1)) <= 65535:
        _fail("restore_target_unavailable")
    return int(match.group(1))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Restore an offline snapshot into a labeled local PostgreSQL 17 container.")
    parser.add_argument("--container", required=True, help="local container labeled nebula.purpose=backup-restore")
    parser.add_argument("--database", required=True, help="explicit database inside that container")
    parser.add_argument("--snapshot", required=True, type=Path, help="verifier-produced plaintext NDJSON")
    parser.add_argument("--user", default="postgres")
    args = parser.parse_args(argv)
    connection = None
    try:
        info = args.snapshot.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            _fail()
        port = _container_port(args.container)
        import pg8000.dbapi
        pg8000.dbapi.paramstyle = "pyformat"
        connection = pg8000.dbapi.connect(host="127.0.0.1", port=port, user=args.user, database=args.database, timeout=5)
        cursor = connection.cursor()
        try:
            with args.snapshot.open("rb") as frames:
                result = restore_snapshot(cursor, frames)
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            cursor.close()
        sys.stdout.write(json.dumps({"status": "restored", **result}, sort_keys=True) + "\n")
        return 0
    except Exception:
        if connection is not None:
            try:
                connection.rollback()
            except Exception:
                pass
        sys.stderr.write("restore failed\n")
        return 1
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
