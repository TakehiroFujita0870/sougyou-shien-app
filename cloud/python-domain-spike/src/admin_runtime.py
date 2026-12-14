"""Compose canonical owner graph administration on one Postgres transaction."""
from __future__ import annotations

import database as default_database
import audit_cache
from nebula.founder_graph_candidate_job_processor import RelationCandidateJobProcessor
from nebula.founder_graph_mcp import McpReadError
from nebula.founder_graph_postgres_admin_read import PostgresGraphAdminReadPort
from nebula.founder_graph_postgres_admin_write import PostgresGraphAdminWritePort
from nebula.founder_graph_postgres_brief_write import PostgresIdeaBriefStore, PostgresIdeaBriefWriteService
from nebula.founder_graph_postgres_job_store import PostgresFounderGraphJobStore
from nebula.graph_admin_mcp import GraphAdminSurface


class _InventoryPort:
    def __init__(self, reader):
        self.owner_id, self.reader = reader.owner_id, reader

    def read_admin_inventory(self):
        return self.reader.inventory()

    def read_admin_legacy_relations(self):
        return self.reader.legacy_relations()


def _fetch_rows(cursor):
    def fetch(sql, params):
        cursor.execute(sql, params)
        if cursor.description is None:
            return ()
        columns = [column[0] for column in cursor.description]
        return tuple(dict(zip(columns, row)) for row in cursor.fetchall())
    return fetch


def _read_ports(cursor, owner_id):
    reader = PostgresGraphAdminReadPort(_fetch_rows(cursor), owner_id=owner_id, transaction_cursor=cursor)
    return _InventoryPort(reader), reader


async def call_admin(env, tool_name, payload, *, owner_id, database=default_database):
    if owner_id != database.OWNER_ID:
        raise McpReadError("permission_denied", "本人の接続が必要です。")
    if tool_name not in {"audit_graph", "propose_graph_cleanup", "apply_graph_cleanup"}:
        raise McpReadError("invalid_input", "管理操作を確認してください。")
    if tool_name == "audit_graph" and getattr(env, "AUDIT_PROJECTION", None) == "generation-v1":
        return await audit_cache.read_page(env, payload, owner_id, database, _read_ports)
    write = tool_name != "audit_graph"
    async with database.cursor_transaction(env, write=write) as cursor:
        reader = PostgresGraphAdminReadPort(
            _fetch_rows(cursor), owner_id=owner_id, transaction_cursor=cursor,
        )
        if write:
            # Constructor acquires the owner lock before any journal/impact
            # reads and verifies that the reader uses this same RC cursor.
            writes = PostgresGraphAdminWritePort(cursor, owner_id=owner_id, reader=reader)
            processor = RelationCandidateJobProcessor(
                jobs=PostgresFounderGraphJobStore(cursor, owner_id=owner_id),
                writes=writes,
                brief_store=PostgresIdeaBriefStore(PostgresIdeaBriefWriteService(cursor, owner_id)),
                worker_id="cloud-graph-admin",
            )
        else:
            writes, processor = _InventoryPort(reader), None
        # Independent deletion authority is server-owned and remains off unless
        # explicitly configured. Caller JSON can never enable it.
        allow_delete = write and getattr(env, "NEBULA_MCP_ALLOW_CLEANUP_DELETE", None) == "1"
        return GraphAdminSurface(writes, reader, processor, allow_delete=allow_delete).call(
            tool_name, payload, owner_id=owner_id,
        )
