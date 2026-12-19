#!/usr/bin/env python3
"""Restore a format-2 snapshot into a disposable local PostgreSQL 17 database."""
from __future__ import annotations

import argparse
from decimal import Decimal
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from nebula.founder_graph_postgres_relational_backup import TABLE_KEYS, export_snapshot
from nebula.founder_graph_postgres_backup import MAX_EXPORT_BYTES, MAX_FRAME_BYTES


class RestoreError(RuntimeError):
    pass


def create_receipt_table(cursor):
    """The v2 schema retains the v1 idempotency receipts without redefining them."""
    cursor.execute("""create table nebula_graph.runtime_receipts (
      owner_id text not null check (length(owner_id) between 1 and 128),
      idempotency_key text not null check (length(idempotency_key) between 1 and 256),
      operation text not null check (length(operation) between 1 and 128),
      fingerprint text not null check (fingerprint ~ '^[a-f0-9]{64}$'),
      receipt jsonb not null check (jsonb_typeof(receipt)='object'),
      created_at timestamptz not null default now(), primary key(owner_id,idempotency_key));
      alter table nebula_graph.runtime_receipts enable row level security;
      grant select on nebula_graph.runtime_receipts to nebula_graph_reader;
      create policy graph_owner_backup_receipts on nebula_graph.runtime_receipts for select
        to nebula_graph_reader using(owner_id='owner-mvp')""")


def fail():
    raise RestoreError("invalid_relational_backup")


def pairs(items):
    obj = {}
    for key, value in items:
        if key in obj:
            fail()
        obj[key] = value
    return obj


def decode(line):
    try:
        return json.loads(line, object_pairs_hook=pairs, parse_float=Decimal,
                          parse_constant=lambda _: fail())
    except Exception:
        fail()


def bounded_frames(stream):
    return iter(lambda: stream.readline(MAX_FRAME_BYTES + 1), b"")


def read_frames(frames):
    lines, size = [], 0
    for frame in frames:
        if type(frame) is not bytes or not frame.endswith(b"\n"):
            fail()
        line = frame[:-1]
        size += len(frame)
        if (not line or b"\n" in line or b"\r" in line or len(line) > MAX_FRAME_BYTES
                or size > MAX_EXPORT_BYTES or len(lines) >= 100000):
            fail()
        lines.append(line)
    if len(lines) < 2:
        fail()
    return lines


def parse_snapshot(lines):
    header, trailer = decode(lines[0]), decode(lines[-1])
    if (type(header) is not dict or set(header) !=
        {"type", "format", "owner_id", "snapshot_started_at"}
        or header["type"] != "header" or header["format"] != "nebula-backup-v2"
        or header["owner_id"] != "owner-mvp" or type(header["snapshot_started_at"]) is not str):
        fail()
    counts = dict.fromkeys(TABLE_KEYS, 0)
    hashes = {key: hashlib.sha256() for key in TABLE_KEYS}
    digest = hashlib.sha256()
    order = {key: i for i, key in enumerate(TABLE_KEYS)}
    previous_table, previous_key = -1, None
    records = []
    for line in lines[1:-1]:
        obj = decode(line)
        if type(obj) is not dict or set(obj) != {"type", "table", "record"} or obj["type"] != "record":
            fail()
        table, row = obj["table"], obj["record"]
        if table not in TABLE_KEYS or type(row) is not dict or row.get("owner_id") != "owner-mvp":
            fail()
        key = []
        for field in TABLE_KEYS[table]:
            value = row.get(field)
            if (table, field) == ("migration_map", "source_key"):
                if type(value) is not list or not value or any(type(x) is not str for x in value):
                    fail()
                key.append(tuple(x.encode("utf-8") for x in value))
                continue
            if type(value) not in (str, int):
                fail()
            key.append(str(value).encode("utf-8"))
        key = tuple(key)
        index = order[table]
        if index < previous_table or (index == previous_table and key <= previous_key):
            fail()
        previous_table, previous_key = index, key
        counts[table] += 1
        hashes[table].update(line + b"\n")
        digest.update(line + b"\n")
        records.append((table, line))
    if (not isinstance(trailer, dict) or type(trailer.get("record_count")) is not int
            or not isinstance(trailer.get("table_counts"), dict)
            or any(type(value) is not int for value in trailer["table_counts"].values())):
        fail()
    if trailer != {"type": "trailer", "record_count": len(records),
                   "table_counts": counts, "table_sha256": {k: v.hexdigest() for k, v in hashes.items()},
                   "records_sha256": digest.hexdigest()}:
        fail()
    return records, counts


def restore_snapshot(cursor, frames):
    """Restore into empty schema tables within the caller's transaction."""
    try:
        lines = read_frames(frames)
        records, counts = parse_snapshot(lines)
        cursor.execute("SAVEPOINT relational_restore")
        try:
            cursor.execute("select set_config('TimeZone','UTC',true),"
                           "set_config('bytea_output','hex',true),set_config('DateStyle','ISO, YMD',true)")
            columns, writable, identities = {}, {}, {}
            for table in TABLE_KEYS:
                cursor.execute("""select a.attname,a.attgenerated,a.attidentity
                  from pg_attribute a where a.attrelid=%s::regclass and a.attnum>0
                  and not a.attisdropped order by a.attnum""", ("nebula_graph." + table,))
                fields = cursor.fetchall()
                if not fields or any(not re.fullmatch(r"[a-z_][a-z_0-9]*", f[0]) for f in fields):
                    fail()
                columns[table] = {f[0] for f in fields}
                writable[table] = [f[0] for f in fields if not f[1]]
                identities[table] = [f[0] for f in fields if f[2]]
                cursor.execute(f'SELECT EXISTS(SELECT FROM nebula_graph."{table}")')
                if cursor.fetchone()[0]:
                    fail()
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")
            for table, line in records:
                row = decode(line)["record"]
                if set(row) != columns[table]:
                    fail()
                fields = writable[table]
                names = ",".join('"' + f + '"' for f in fields)
                override = " OVERRIDING SYSTEM VALUE" if identities[table] else ""
                cursor.execute(f'INSERT INTO nebula_graph."{table}" ({names}){override} '
                               f'SELECT {names} FROM jsonb_populate_record('
                               f'NULL::nebula_graph."{table}",(%s::jsonb)->\'record\')', (line.decode("utf-8"),))
            for table, fields in identities.items():
                for field in fields:
                    cursor.execute("select pg_get_serial_sequence(%s,%s)", ("nebula_graph." + table, field))
                    sequence = cursor.fetchone()[0]
                    if not sequence:
                        fail()
                    if counts[table]:
                        cursor.execute(f'SELECT max("{field}") FROM nebula_graph."{table}"')
                        maximum = cursor.fetchone()[0]
                        cursor.execute("select setval(%s::regclass,%s,true)", (sequence, maximum))
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

            def fetch(sql, params):
                values = []
                def bind(match):
                    values.append(params[match.group(1)])
                    return "%s"
                cursor.execute(re.sub(r"%\((\w+)\)s", bind, sql), tuple(values))
                return [{"frame_order": r[0], "frame": r[1]} for r in cursor.fetchall()]

            restored = export_snapshot(fetch, owner_id="owner-mvp").splitlines()
            if restored[1:] != lines[1:]:
                fail()
            cursor.execute("RELEASE SAVEPOINT relational_restore")
        except Exception:
            cursor.execute("ROLLBACK TO SAVEPOINT relational_restore")
            cursor.execute("RELEASE SAVEPOINT relational_restore")
            raise
    except Exception:
        raise RestoreError("relational_restore_failed") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stdin", action="store_true", required=True)
    parser.parse_args()
    try:
        spec = importlib.util.spec_from_file_location("relational_test", ROOT / "scripts/cloud/test-relational.py")
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        with runner.isolated_postgres(private=True) as connect, connect() as db:
            cursor = db.cursor()
            cursor.execute("""create role anon; create role authenticated; create role service_role bypassrls;
              create role nebula_graph_reader; create role nebula_graph_writer; create schema nebula_graph""")
            create_receipt_table(cursor)
            for path in sorted((ROOT / "scripts/cloud/relational").glob("[0-9]*.sql")):
                cursor.execute(path.read_text(encoding="utf-8"))
            cursor.execute("BEGIN")
            restore_snapshot(cursor, bounded_frames(sys.stdin.buffer))
            cursor.execute("COMMIT")
        print("Relational backup restored and verified in isolated PostgreSQL 17.")
    except Exception:
        print("relational_restore_failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
