import pytest

from nebula.founder_graph_postgres_brief_read import _BRIEF_HISTORY
from nebula.founder_graph_postgres_index import _INDEX_NODE_IDENTITY
from nebula.founder_graph_postgres_mcp_read import _FETCH_FAMILY, _FETCH_MANY_TARGETS
from nebula.founder_graph_postgres_search import (
    _READ_ASSERTION_FAMILIES, _READ_NEIGHBORHOOD_EDGES, _READ_NODE_FAMILIES, _READ_NODE_ROWS,
)
from nebula.founder_graph_postgres_relational_search import relational_search_sql


@pytest.mark.parametrize("query", [
    _FETCH_FAMILY, _FETCH_MANY_TARGETS, _READ_NODE_ROWS, _READ_NODE_FAMILIES,
    _READ_ASSERTION_FAMILIES, _READ_NEIGHBORHOOD_EDGES, _INDEX_NODE_IDENTITY, _BRIEF_HISTORY,
])
def test_only_known_queries_are_rewritten(query):
    typed = (query.replace("nebula_graph.base_nodes", "nebula_graph.typed_nodes")
             .replace("nebula_graph.read_nodes", "nebula_graph.typed_nodes")
             .replace("nebula_graph.read_relationships", "nebula_graph.typed_relationships"))
    rewritten = relational_search_sql(query)
    assert rewritten != query and relational_search_sql(typed) == rewritten
    assert "nebula_graph.record_shapes" in rewritten
    assert "%(owner_id)s" in rewritten
    assert relational_search_sql(query + " ") == query + " "


def test_unknown_sql_is_unchanged():
    assert relational_search_sql("select * from nebula_graph.typed_nodes") == "select * from nebula_graph.typed_nodes"
