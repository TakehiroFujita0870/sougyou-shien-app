"""Routing and opt-in PostgreSQL parity checks for relational reads."""
import importlib.util
import json
import os
from pathlib import Path

import pytest

from nebula import founder_graph_postgres_read as legacy
from nebula.founder_graph_postgres_admin_read import _EDGE_PAGE
from nebula.founder_graph_postgres_relational_read import relational_read_sql


@pytest.mark.parametrize("name", [
    "_HOME", "_BRIEFS", "_GRAPH_NODES", "_GRAPH_EDGES", "_FACET_NODES",
])
def test_relational_read_routes_known_queries(name):
    sql = getattr(legacy, name)
    assert relational_read_sql(sql) != sql
    assert "nebula_graph." in relational_read_sql(sql)


def test_relational_read_preserves_unrecognized_queries():
    assert relational_read_sql(legacy._CITATIONS) == legacy._CITATIONS
    assert relational_read_sql("SELECT 1") == "SELECT 1"


@pytest.mark.skipif(os.getenv("NEBULA_RELATIONAL_READ_TEST") != "1",
                    reason="Requires disposable PostgreSQL 17 via Docker")
def test_relational_reads_match_typed_legacy_queries(monkeypatch):
    import pg8000.dbapi as pg

    root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location(
        "relational_test_runner", root / "scripts/cloud/test-relational.py"
    )
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    monkeypatch.setattr(pg, "paramstyle", "pyformat")
    schemas = root / "scripts/cloud/relational"
    with runner.isolated_postgres() as connect, connect() as db:
        cursor = db.cursor()
        cursor.execute("""
          create role anon; create role authenticated; create role service_role bypassrls;
          create role nebula_graph_reader; create role nebula_graph_writer;
          create schema nebula_graph
        """)
        for path in sorted(schemas.glob("[0-9]*.sql")):
            cursor.execute(path.read_text(encoding="utf-8"))
        for path in sorted((schemas / "tests").glob("*.sql")):
            cursor.execute(path.read_text(encoding="utf-8"))
        fixtures = [
            ("test-facet", "facet", {"namespace": "region", "value": "A",
                                    "normalized_value": "a"}, None),
            ("test-private", "asset", {"name": "Private", "kind": "knowledge",
                                       "details": {"note": "private"}}, "local_only"),
            ("test-relation", "relation_assertion", {
                "source_kind": "idea", "source_id": "proj-idea", "target_kind": "facet",
                "target_id": "test-facet", "predicate": "CLASSIFIED_AS",
                "assertion_family_id": "test-relation", "basis": "external_evidence",
                "evidence_ids": [], "valid_from": "2030-01-01T00:00:00Z",
                "provenance_id": "test-provenance",
            }, "shareable"),
        ]
        records = []
        for identity, kind, fields, policy in fixtures:
            body = dict(fields, id=identity, owner_id="owner-mvp", status="proposed"
                        if kind == "relation_assertion" else "active",
                        egress_policy=policy or "shareable", created_at="2030-01-01T00:00:00Z")
            if kind != "facet":
                body["revision"] = 1
            properties = dict(id=identity, owner_id="owner-mvp", node_type=kind,
                              status=body["status"], egress_policy=body["egress_policy"],
                              payload_json=json.dumps(body))
            if "revision" in body:
                properties["revision"] = body["revision"]
            records.append(dict(record_type="node", element_id="element-" + identity,
                                labels=[kind], properties=properties))
        cursor.execute("select load_entities(prepare_nodes(%s::jsonb))", (json.dumps(records),))
        params = {
            "after": "", "limit": 100, "owner_id": "owner-mvp", "node_types": list(legacy._HOME_KINDS),
            "visible_kinds": list(legacy._VISIBLE_KINDS),
            "non_current": list(legacy._NON_CURRENT),
            "ids": ["proj-idea", "proj-brief-1", "proj-brief-2", "test-facet", "test-relation"],
        }
        for name in ("_HOME", "_BRIEFS", "_GRAPH_NODES", "_GRAPH_EDGES", "_FACET_NODES", "_EDGE_PAGE"):
            original = _EDGE_PAGE if name == '_EDGE_PAGE' else getattr(legacy, name)
            reference = original.replace("nebula_graph.read_nodes", "nebula_graph.typed_nodes")
            reference = reference.replace("nebula_graph.read_relationships",
                                          "nebula_graph.typed_relationships")
            cursor.execute(reference, params)
            expected = cursor.fetchall()
            cursor.execute(relational_read_sql(original), params)
            assert cursor.fetchall() == expected, name
