from __future__ import annotations

import json

from nebula.founder_graph import (
    Asset,
    EgressPolicy,
    Idea,
    NodeType,
    RelationAssertion,
    RelationAssertionBasis,
    RelationType,
    RelationshipStatus,
    Status,
)
from nebula.founder_graph_facet_hierarchy import project_facet_region
from nebula.founder_graph_postgres_read import PostgresGraphViewStore, PostgresHomeStore
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_neo4j_idea_brief import _serialize_persisted_idea_brief
from nebula.idea_brief import IdeaBriefSection, IdeaBriefVersion
from nebula.local_graph_view import read_local_graph
from nebula.local_home import read_local_home


OWNER = "owner-fixture"


def node(identity, kind, payload, *, status="active"):
    return {
        "id": identity, "owner_id": OWNER, "node_type": kind, "status": status,
        "payload_json": json.dumps({"id": identity, "owner_id": OWNER, **payload}),
    }


def valid_citation():
    evidence = {
        "id": "e1", "owner_id": OWNER, "status": "active", "egress_policy": "shareable",
        "claim_id": "cl1", "content_chunk_id": "ch1", "source_revision_id": "rev1",
        "material_id": None, "excerpt": "", "locator": "chars:1-4",
        "char_start": 1, "char_end": 4, "content_hash": "hash1",
    }
    claim = {"id": "cl1", "owner_id": OWNER, "status": "active"}
    chunk = {"id": "ch1", "owner_id": OWNER, "status": "active",
             "source_revision_id": "rev1", "text_hash": "hash1"}
    revision = {"id": "rev1", "owner_id": OWNER, "status": "active",
                "egress_policy": "shareable", "source_id": "src1"}
    source = {"id": "src1", "owner_id": OWNER, "status": "active",
              "egress_policy": "shareable", "current_revision_id": "rev1",
              "title": "Public source", "locator": "https://example.test/source"}
    return {
        "evidence_id": "e1", "evidence_owner_id": OWNER, "evidence_status": "active",
        "evidence_egress_policy": "shareable", "evidence_payload_json": json.dumps(evidence),
        "evidence_edge_count": 1, "revision_edge_count": 1, "source_history_edge_count": 1,
        "source_current_edge_count": 1, "source_current_edge_total": 1,
        "claim_id": "cl1", "claim_owner_id": OWNER, "claim_status": "active",
        "claim_payload_json": json.dumps(claim),
        "lineages": [{
            "chunk_id": "ch1", "chunk_labels": ["ContentChunk"], "chunk_owner_id": OWNER,
            "chunk_status": "active", "chunk_source_revision_id": "rev1",
            "chunk_payload_json": json.dumps(chunk), "revision_id": "rev1",
            "revision_owner_id": OWNER, "revision_status": "active",
            "revision_payload_json": json.dumps(revision), "source_id": "src1",
            "source_owner_id": OWNER, "source_status": "active",
            "source_payload_json": json.dumps(source),
        }],
    }


class FakeReader:
    def __init__(self):
        self.calls = []
        self.home = [node("asset-1", "asset", {
            "name": "Strength", "kind": "knowledge", "description": "A fixture",
            "created_at": "2026-12-01T00:00:00Z",
        })]
        self.graph_nodes = [
            node("idea-1", "idea", {"title": "Idea", "created_at": "2026-12-01T00:00:00Z"}),
            node("asset-1", "asset", {"name": "Strength", "created_at": "2026-12-01T00:00:00Z"}),
        ]
        self.graph_edges = [{"source": "idea-1", "target": "asset-1",
                             "relation": "INSPIRED_BY", "relation_owner": OWNER}]
        self.briefs = []
        self.citations = [valid_citation()]
        self.facet_nodes = [{
            "id": "facet-1", "owner_id": OWNER, "node_type": "facet",
            "revision": 1, "status": "active", "egress_policy": "shareable",
            "payload_json": json.dumps({"id": "facet-1", "owner_id": OWNER,
                "namespace": "topic", "value": "Food", "egress_policy": "shareable"}),
            "has_successor": False,
        }]

    def __call__(self, sql, params):
        self.calls.append((sql, params))
        if "WITH e AS" in sql:
            return self.citations
        if "ANY(%(evidence_ids)s)" in sql:
            return [{"id": "e1"}]
        if "LIMIT 2501" in sql:
            return self.graph_nodes
        if "SELECT a.record->'properties'" in sql:
            return self.graph_edges
        if "ARRAY['facet','idea','asset','relation_assertion']" in sql:
            return self.facet_nodes
        if "IdeaBriefVersion" in sql:
            return self.briefs
        return self.home


def test_home_adapter_binds_owner_and_feeds_existing_projection():
    reader = FakeReader()
    store = PostgresHomeStore(reader)

    rows = store.read_home(OWNER)
    projected = read_local_home(store, owner_id=OWNER)

    assert rows == tuple(reader.home)
    assert projected["status"] == "ready"
    assert projected["assets"][0]["name"] == "Strength"
    sql, params = reader.calls[0]
    assert params == {"owner_id": OWNER, "node_types": ["idea", "asset", "owner_profile"]}
    assert "%(owner_id)s" in sql
    assert "record->'properties'" in sql and "payload_json" in sql
    assert OWNER not in sql


def test_graph_adapter_feeds_existing_graph_projection_and_binds_filters():
    reader = FakeReader()
    store = PostgresGraphViewStore(reader)

    result = read_local_graph(store, owner_id=OWNER)

    assert result["status"] == "ready"
    assert {"source": "idea-1", "target": "asset-1", "label": "INSPIRED_BY"} in result["edges"]
    graph_calls = [call for call in reader.calls if "LIMIT 2501" in call[0]]
    assert len(graph_calls) == 1
    assert graph_calls[0][1]["owner_id"] == OWNER
    edge_call = next(call for call in reader.calls if "SELECT a.record->'properties'" in call[0])
    assert edge_call[1] == {"owner_id": OWNER, "ids": ["asset-1", "idea-1"]}
    assert OWNER not in graph_calls[0][0]


def test_citations_require_current_owner_bound_evidence_lineage():
    reader = FakeReader()
    store = PostgresHomeStore(reader)

    result = store.read_citations(OWNER, ["e1"])

    assert result == {"e1": {"url": "https://example.test/source", "title": "Public source"}}
    sql, params = reader.calls[0]
    assert params == {"owner_id": OWNER, "evidence_ids": ["e1"]}
    assert "Evidence" in sql and "CURRENT_SOURCE_REVISION" in sql

    stale = valid_citation()
    source = json.loads(stale["lineages"][0]["source_payload_json"])
    source["current_revision_id"] = "rev-old"
    stale["lineages"][0]["source_payload_json"] = json.dumps(source)
    reader.citations = [stale]
    assert store.read_citations(OWNER, ["e1"]) == {}


def test_citations_reject_ambiguous_or_incomplete_lineage():
    reader = FakeReader()
    reader.citations = [valid_citation()]
    reader.citations[0]["source_current_edge_total"] = 2
    store = PostgresHomeStore(reader)

    assert store.read_citations(OWNER, ["e1"]) == {}
    assert store.read_citations(OWNER, []) == {}


def test_citations_reject_invalid_chunk_labels_and_character_ranges():
    reader = FakeReader()
    store = PostgresHomeStore(reader)

    for labels in (None, "ContentChunkSuffix", "not-a-label-list"):
        row = valid_citation()
        row["lineages"][0]["chunk_labels"] = labels
        reader.citations = [row]
        assert store.read_citations(OWNER, ["e1"]) == {}

    for start, end in (("1", 4), (True, 4), (-1, 4), (4, 4)):
        row = valid_citation()
        evidence = json.loads(row["evidence_payload_json"])
        evidence["char_start"], evidence["char_end"] = start, end
        evidence["locator"] = f"chars:{start}-{end}"
        row["evidence_payload_json"] = json.dumps(evidence)
        reader.citations = [row]
        assert store.read_citations(OWNER, ["e1"]) == {}


def test_graph_citation_uses_current_brief_and_validated_lineage():
    idea = Idea(id="idea-1", owner_id=OWNER, title="Idea", status=Status.DRAFT,
                egress_policy=EgressPolicy.SHAREABLE)
    idea_props = node_properties(idea)
    reader = FakeReader()
    reader.home = [{
        "id": idea.id, "owner_id": OWNER, "node_type": "idea",
        "status": idea_props["status"], "payload_json": idea_props["payload_json"],
    }]
    reader.graph_nodes = [
        {"id": idea.id, "owner_id": OWNER, "node_type": "idea", "status": idea_props["status"],
         "payload_json": idea_props["payload_json"], "has_successor": False},
        node("src1", "source", {"title": "Public source", "locator": "https://example.test/source",
                                "egress_policy": "shareable"}),
    ]
    reader.graph_edges = []
    brief = IdeaBriefVersion(
        id="brief-1", owner_id=OWNER, idea_lineage_root_id=idea.id, based_on_idea_id=idea.id,
        egress_policy="shareable",
        sections=(IdeaBriefSection(index=0, content="Current content", evidence_ids=("e1",)),),
    )
    brief_props = _serialize_persisted_idea_brief(brief)
    reader.briefs = [{
        "id": brief.id, "owner_id": OWNER, "root_id": idea.id, "revision": 1,
        "supersedes_id": None, "payload_json": brief_props["payload_json"],
    }]
    home_projection = read_local_home(PostgresHomeStore(reader), owner_id=OWNER)
    assert home_projection["ideas"][0]["brief_revision"] == 1
    citations = PostgresGraphViewStore(reader).read_idea_citations(OWNER, ["idea-1"])
    assert citations == ({"idea_id": "idea-1", "source_id": "src1", "evidence_id": "e1",
                         "url": "https://example.test/source"},)

    result = read_local_graph(PostgresGraphViewStore(reader), owner_id=OWNER)

    assert result["edges"] == [{"source": "idea-1", "target": "src1", "label": "CITES"}]
    assert "e1" not in json.dumps(result)


def test_graph_citations_preserve_requested_idea_order():
    reader = FakeReader()
    reader.home = []
    reader.graph_nodes = []
    reader.briefs = []
    for index in (1, 2):
        identity = f"idea-{index}"
        idea = Idea(id=identity, owner_id=OWNER, title=identity, status=Status.DRAFT,
                    egress_policy=EgressPolicy.SHAREABLE)
        props = node_properties(idea)
        reader.home.append({
            "id": identity, "owner_id": OWNER, "node_type": "idea",
            "status": props["status"], "payload_json": props["payload_json"],
        })
        brief = IdeaBriefVersion(
            id=f"brief-{index}", owner_id=OWNER, idea_lineage_root_id=identity,
            based_on_idea_id=identity, egress_policy="shareable",
            sections=(IdeaBriefSection(index=0, content="Current content", evidence_ids=("e1",)),),
        )
        brief_props = _serialize_persisted_idea_brief(brief)
        reader.briefs.append({
            "id": brief.id, "owner_id": OWNER, "root_id": identity, "revision": 1,
            "supersedes_id": None, "payload_json": brief_props["payload_json"],
        })

    home = read_local_home(PostgresHomeStore(reader), owner_id=OWNER)
    assert len(home["ideas"]) == 2
    assert all(idea["brief_citations"][0][0]["url"] == "https://example.test/source" for idea in home["ideas"])
    assert [params["evidence_ids"] for _, params in reader.calls if "evidence_ids" in params] == [["e1"]]

    reader.calls.clear()
    citations = PostgresGraphViewStore(reader).read_idea_citations(OWNER, ["idea-2", "idea-1"])

    assert [row["idea_id"] for row in citations] == ["idea-2", "idea-1"]
    assert [params["evidence_ids"] for _, params in reader.calls if "evidence_ids" in params] == [["e1"]]


def test_home_projection_rejects_brief_query_overflow_at_501():
    reader = FakeReader()
    reader.home = []
    reader.briefs = [{}] * 501

    result = read_local_home(PostgresHomeStore(reader), owner_id=OWNER)

    assert result["status"] == "failed"
    brief_query = next(sql for sql, _ in reader.calls if "IdeaBriefVersion" in sql)
    assert "LIMIT 501" in brief_query


def test_facet_adapter_returns_pure_hierarchy_projection():
    reader = FakeReader()
    store = PostgresGraphViewStore(reader)

    result = store.read_facet_region(OWNER, "facet-1", 0)

    assert result == ()
    sql, params = reader.calls[0]
    assert params["owner_id"] == OWNER
    assert set(params["non_current"]) == {"deleted", "archived", "superseded", "retracted", "expired", "cancelled", "revoked"}
    assert "record->'properties'" in sql
    assert OWNER not in sql


def _facet_region_fixture(*, asset_status=Status.ACTIVE, evidence_ids=("e1",),
                          assertion_status=RelationshipStatus.INFERRED.value):
    asset = Asset(
        id="asset-classified", owner_id=OWNER, name="Synthetic asset",
        status=asset_status, egress_policy=EgressPolicy.SHAREABLE,
    )
    properties = node_properties(asset)
    asset_row = {
        "id": asset.id, "owner_id": OWNER, "node_type": "asset",
        "revision": properties["revision"], "status": properties["status"],
        "egress_policy": properties["egress_policy"], "payload_json": properties["payload_json"],
        "has_successor": False,
    }
    facet_row = {
        "id": "facet-1", "owner_id": OWNER, "node_type": "facet",
        "revision": 1, "status": "active", "egress_policy": "shareable",
        "payload_json": json.dumps({"id": "facet-1", "owner_id": OWNER,
            "namespace": "topic", "value": "Food", "egress_policy": "shareable"}),
        "has_successor": False,
    }
    assertion_row = {
        "id": "classification-1", "owner_id": OWNER, "node_type": "relation_assertion",
        "status": assertion_status, "egress_policy": "shareable", "has_successor": False,
        "payload_json": json.dumps({
            "id": "classification-1", "owner_id": OWNER, "status": assertion_status,
            "predicate": "CLASSIFIED_AS", "source_id": asset.id, "target_id": "facet-1",
            "source_kind": "asset", "target_kind": "facet", "evidence_ids": list(evidence_ids),
            "egress_policy": "shareable",
        }),
    }
    reader = FakeReader()
    reader.facet_nodes = [facet_row, asset_row, assertion_row]
    return reader


def test_facet_region_omits_archived_asset_heads_even_when_classified():
    reader = _facet_region_fixture(asset_status=Status.ARCHIVED)

    result = PostgresGraphViewStore(reader).read_facet_region(OWNER, "facet-1", 0)

    assert result == ()


def test_facet_region_requires_current_validated_citation_lineage():
    reader = _facet_region_fixture()
    reader.citations[0]["source_current_edge_total"] = 2

    result = PostgresGraphViewStore(reader).read_facet_region(OWNER, "facet-1", 0)

    assert result == ()
    assert any("WITH e AS" in sql for sql, _ in reader.calls)


def test_facet_region_includes_shareable_asset_with_valid_evidence():
    reader = _facet_region_fixture()

    result = PostgresGraphViewStore(reader).read_facet_region(OWNER, "facet-1", 0)

    assert len(result) == 1
    assert result[0].entity.id == "asset-classified"
    assert result[0].classification_evidence_ids == ("e1",)


def test_facet_region_rejects_inferred_classification_without_evidence():
    reader = _facet_region_fixture(evidence_ids=())

    result = PostgresGraphViewStore(reader).read_facet_region(OWNER, "facet-1", 0)

    assert result == ()


def test_facet_region_passes_brief_hypothesis_proposal_without_external_evidence(monkeypatch):
    idea = Idea(id="idea-brief-hypothesis", owner_id=OWNER, title="Synthetic idea",
                status=Status.ACTIVE, egress_policy=EgressPolicy.SHAREABLE)
    properties = node_properties(idea)
    idea_row = {
        "id": idea.id, "owner_id": OWNER, "node_type": "idea",
        "revision": properties["revision"], "status": properties["status"],
        "egress_policy": properties["egress_policy"], "payload_json": properties["payload_json"],
        "has_successor": False,
    }
    assertion = RelationAssertion(
        id="brief-hypothesis-classification", owner_id=OWNER,
        source_id=idea.id, target_id="facet-1", source_kind=NodeType.IDEA,
        target_kind=NodeType.FACET, predicate=RelationType.CLASSIFIED_AS,
        assertion_family_id="brief-hypothesis-family", status=RelationshipStatus.PROPOSED,
        basis=RelationAssertionBasis.BRIEF_HYPOTHESIS, egress_policy=EgressPolicy.SHAREABLE,
        based_on_brief_id="brief-current",
    )
    assertion_properties = node_properties(assertion)
    assertion_row = {
        "id": assertion.id, "owner_id": OWNER, "node_type": "relation_assertion",
        "status": assertion_properties["status"], "egress_policy": assertion_properties["egress_policy"],
        "payload_json": assertion_properties["payload_json"], "has_successor": False,
    }
    reader = FakeReader()
    reader.facet_nodes = [reader.facet_nodes[0], idea_row, assertion_row]
    passed = {}

    def capture_projection(facets, taxonomy, entities, classifications, **kwargs):
        passed.update({
            "facets": tuple(facets), "taxonomy": tuple(taxonomy),
            "entities": tuple(entities), "classifications": tuple(classifications),
            **kwargs,
        })
        return ()

    monkeypatch.setattr(
        "nebula.founder_graph_postgres_read.project_facet_region", capture_projection,
    )

    result = PostgresGraphViewStore(reader).read_facet_region(OWNER, "facet-1", 0)

    assert result == ()
    assert len(passed["classifications"]) == 1
    classification = passed["classifications"][0]
    assert classification.status == RelationshipStatus.PROPOSED.value
    assert classification.evidence_ids == ()
    assert not any("WITH e AS" in sql for sql, _ in reader.calls)
    assert project_facet_region(
        passed["facets"], passed["taxonomy"], passed["entities"], passed["classifications"],
        owner_id=OWNER, root_facet_id="facet-1", max_facet_depth=0,
    ) == ()
