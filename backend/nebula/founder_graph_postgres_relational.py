"""Route the private SQL templates without rewriting any parameter or result."""
from __future__ import annotations

import re

from .founder_graph_postgres_relational_read import relational_read_sql
from .founder_graph_postgres_relational_search import relational_search_sql

# Only table identifiers in our own SQL. External content travels as parameters.
_TABLES = {
    "base_nodes": "typed_nodes",
    "read_nodes": "typed_nodes",
    "read_relationships": "typed_relationships",
    "runtime_nodes": "input_nodes",
    "runtime_relationships": "input_edges",
    "aggregate_snapshots": "input_states",
}
_SOURCE = re.compile(r"\bnebula_graph\.(" + "|".join(_TABLES) + r")\b")


def relational_sql(sql: str) -> str:
    candidate = relational_search_sql(relational_read_sql(sql))
    return _SOURCE.sub(lambda match: "nebula_graph." + _TABLES[match.group(1)], candidate)


class RelationalCursor:
    """A request-scoped adapter. No SQL retry or fallback to the previous store."""

    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, sql, *args, **kwargs):
        self._cursor.execute(relational_sql(sql), *args, **kwargs)
        return self

    def __getattr__(self, name):
        return getattr(self._cursor, name)
