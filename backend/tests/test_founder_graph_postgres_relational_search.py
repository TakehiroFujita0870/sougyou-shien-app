import pytest

from nebula.founder_graph_postgres_brief_read import _BRIEF_HISTORY
from nebula.founder_graph_postgres_index import _INDEX_NODE_IDENTITY
from nebula.founder_graph_postgres_mcp_read import _FETCH_FAMILY, _FETCH_MANY_TARGETS
from nebula.founder_graph_postgres_search import (
    _EXACT_TITLE_CANDIDATES, _READ_ASSERTION_FAMILIES, _READ_NEIGHBORHOOD_EDGES, _READ_NODE_FAMILIES, _READ_NODE_ROWS,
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


def test_exact_title_hydrates_only_the_ranked_identity_in_both_read_paths():
    query = _EXACT_TITLE_CANDIDATES
    rewritten = relational_search_sql(query)
    assert rewritten == relational_search_sql(query.replace("nebula_graph.read_nodes", "nebula_graph.typed_nodes"))
    assert "nebula_graph.read_nodes" not in rewritten
    assert rewritten.index("limit %(candidate_limit)s") < rewritten.index("cross join lateral")
    assert "n.owner_id=d.owner_id and n.id=d.node_id and n.kind=d.node_type" in rewritten
    assert "n.element_id=d.element_id" in rewritten
    assert rewritten.partition("select node.owner_id")[2] == query.partition("select node.owner_id")[2]
    assert relational_search_sql(query + " ") == query + " "


def test_unknown_sql_is_unchanged():
    assert relational_search_sql("select * from nebula_graph.typed_nodes") == "select * from nebula_graph.typed_nodes"
