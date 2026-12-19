from copy import deepcopy
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from nebula.graph_admin_audit import safe_graph
from nebula.graph_grounding_projection import compare_grounding_projection, verified_grounding


def fixture():
    def node(id, kind, **fields):
        return dict(id=id, node_type=kind, owner_id="owner", status="active", egress_policy="shareable", **fields)

    digest = sha256("根拠".encode()).hexdigest()
    nodes = {
        "claim": node("claim", "claim", evidence_ids=[]),
        "ev": node("ev", "evidence", claim_id="claim", content_chunk_id="chunk", source_revision_id="rev",
                   material_id=None, excerpt="", polarity="supports", char_start=0, char_end=2,
                   locator="chars:0-2", content_hash=digest),
        "chunk": node("chunk", "content_chunk", source_revision_id="rev", text="根拠", text_hash=digest, char_start=0, char_end=2),
        "rev": node("rev", "source_revision", source_id="source"),
        "source": node("source", "source", current_revision_id="rev"),
    }
    links = [("ev", "EVIDENCE_FROM", "chunk"), ("rev", "HAS_CHUNK", "chunk"),
             ("source", "HAS_SOURCE_REVISION", "rev"), ("source", "CURRENT_SOURCE_REVISION", "rev")]
    return nodes, links


def project(nodes, links=()):
    return verified_grounding(nodes, nodes, links, "owner")


@pytest.mark.parametrize("polarity,relation", [
    ("supports", "SUPPORTED_BY"), ("contradicts", "CONTRADICTED_BY"), ("neutral", "REFERENCES_EVIDENCE"),
])
def test_saved_one_way_references_without_report_or_physical_edges(polarity, relation):
    nodes, links = fixture()
    nodes["ev"]["polarity"] = polarity
    expected = {("claim", relation, "ev", "grounding"), ("ev", "EVIDENCE_FROM", "rev", "grounding")}
    assert project(nodes) == expected
    assert project(nodes, links) == expected
    nodes["claim"]["evidence_ids"] = ["ev"]
    assert project(nodes, links) == expected


@pytest.mark.parametrize("identity,field,value", [
    ("ev", "owner_id", "other"), ("ev", "egress_policy", "local_only"),
    ("ev", "status", "retracted"), ("ev", "polarity", "unknown"),
    ("ev", "content_hash", "b" * 64), ("ev", "char_start", True),
    ("claim", "evidence_ids", ["other"]), ("claim", "status", "superseded"),
    ("claim", "egress_policy", "local_only"), ("source", "current_revision_id", "old"),
    ("source", "egress_policy", "local_only"), ("rev", "status", "archived"),
    ("chunk", "owner_id", "other"), ("chunk", "text", "変更"), ("chunk", "char_end", 3),
])
def test_invalid_or_conflicting_references_are_omitted(identity, field, value):
    nodes, links = fixture()
    nodes[identity][field] = value
    assert project(nodes, links) == set()


def test_missing_source_does_not_invent_revision_and_conflicting_physical_links_are_rejected():
    nodes, links = fixture()
    assert project(nodes, links + [("ev", "EVIDENCE_FROM", "other")]) == set()
    assert project(nodes, links + [("ev", "EVIDENCE_FROM", "rev")]) == set()
    assert project(nodes, links + [("claim", "CONTRADICTED_BY", "ev")]) == set()
    assert project(nodes, links + [("source", "CURRENT_SOURCE_REVISION", "other")]) == set()
    assert project(nodes, links + [links[0]]) == set()
    nodes["ev"].update(content_chunk_id=None, source_revision_id=None, material_id="material")
    assert project(nodes) == set()
    nodes["material"] = dict(nodes["claim"], id="material", node_type="research_material")
    assert project(nodes) == {("claim", "SUPPORTED_BY", "ev", "grounding")}
    nodes["ev"]["claim_id"] = None
    assert project(nodes) == set()


def test_audit_deduplicates_existing_links_and_compares_same_node_set():
    nodes, links = fixture()
    class Writes:
        owner_id = "owner"
        def read_admin_inventory(self):
            return deepcopy(nodes), list(links)
        def read_admin_legacy_relations(self):
            return []
    class Reads:
        def fetch_many(self, ids, *, owner_id):
            return {id: SimpleNamespace(id=id, owner_id=owner_id, node_type=nodes[id]["node_type"],
                    fields=nodes[id]) for id in ids}
        def fetch_idea_brief_ids(self, ids, *, owner_id):
            return {}
    graph, _, _ = safe_graph(Writes(), Reads())
    summary = graph["summary"]["grounding_projection"]
    assert summary["added_by_category"] == {"grounding": 2}
    assert summary["removed_by_category"] == {}
    assert {n["id"] for n in graph["collections"]["nodes"]} == set(nodes)
    assert graph["summary"]["edge_categories"].get("semantic", 0) == 0
    links.append(("claim", "SUPPORTED_BY", "ev"))
    graph, _, _ = safe_graph(Writes(), Reads())
    assert graph["summary"]["grounding_projection"]["added_by_category"] == {"grounding": 1}
    assert compare_grounding_projection(nodes, [], [])["newly_connected_count"] == 0

    nodes["chunk"]["egress_policy"] = "local_only"
    graph, _, _ = safe_graph(Writes(), Reads())
    assert "chunk" not in json.dumps(graph) and "根拠" not in json.dumps(graph, ensure_ascii=False)
    assert graph["summary"]["grounding_projection"]["added_by_category"] == {"grounding": 1}
    before = graph["snapshot_id"]
    nodes["invisible"] = dict(nodes["claim"], id="invisible", egress_policy="local_only")
    assert safe_graph(Writes(), Reads())[0]["snapshot_id"] == before

    links.append(("claim", "CONTRADICTED_BY", "ev"))
    graph, _, _ = safe_graph(Writes(), Reads())
    assert not any(edge["source_id"] == "claim" for edge in graph["collections"]["edges"])
    assert graph["summary"]["grounding_projection"]["removed_by_category"] == {"grounding": 2}


@pytest.mark.parametrize("restricted", [
    ("claim", "SUPPORTED_BY", "ev"), ("ev", "EVIDENCE_FROM", "rev"),
    ("claim", "CONTRADICTED_BY", "ev"), ("claim", "REFERENCES_EVIDENCE", "ev"),
    ("rev", "HAS_CHUNK", "chunk"), ("source", "CURRENT_SOURCE_REVISION", "rev"),
])
def test_projection_does_not_reintroduce_a_private_correspondence(restricted):
    nodes, links = fixture()
    assert not verified_grounding(nodes, nodes, links, "owner", {restricted})
