from dataclasses import replace
import json

import pytest

from nebula.founder_graph import Asset, EgressPolicy, Idea, Status
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_neo4j_idea_brief import _serialize_persisted_idea_brief
from nebula.founder_graph_postgres_brief_read import _BRIEF_HISTORY, _BRIEF_ROOT
from nebula.founder_graph_postgres_provenance import read_postgres_graph_provenance
from nebula.founder_graph_postgres_read import _GRAPH_NODES
from nebula.idea_brief import IdeaBriefSection, IdeaBriefVersion
from nebula.local_graph_provenance import GraphProvenanceNotFound


def _row(identity, kind, status, *, policy="shareable", **fields):
    payload = dict(id=identity, owner_id="owner", status=status, egress_policy=policy)
    return {**payload, "node_type": kind, "has_successor": False, "payload_json": json.dumps({**payload, **fields})}


class Snapshot:
    def __init__(self):
        shared = dict(owner_id="owner", status=Status.ACTIVE, egress_policy=EgressPolicy.SHAREABLE)
        self.idea = Idea(id="idea", title="Idea", **shared)
        self.asset = Asset(id="asset", name="Skill", **shared)
        self.rows = [
            {"supersedes_id": None, **node_properties(self.idea), "has_successor": False},
            {"supersedes_id": None, **node_properties(self.asset), "has_successor": False},
            _row("ra", "relation_assertion", "proposed", predicate="REUSES",
                 source_id="idea", source_kind="idea", target_id="asset", target_kind="asset",
                 based_on_brief_id="brief", based_on_brief_section_index=2,
                 valid_from="2000-01-01T00:00:00+00:00", evidence_ids=["public", "private"]),
            _row("public", "evidence", "active", polarity="supports", confidence=0.8, excerpt="never return"),
            _row("private", "evidence", "active", policy="local_only", polarity="neutral", confidence=0.7),
        ]
        self.brief = IdeaBriefVersion(
            id="brief", owner_id="owner", based_on_idea_id="idea", idea_lineage_root_id="idea",
            egress_policy="shareable", sections=(
                IdeaBriefSection(index=0, content="unrelated"),
                IdeaBriefSection(index=2, content="Exact chapter", evidence_ids=("public", "private")),
            ),
        )
        self.newer = False
        self.calls = []

    def fetch(self, sql, params):
        self.calls.append(sql)
        assert params["owner_id"] == "owner"
        if sql == _GRAPH_NODES:
            return self.rows
        if sql == _BRIEF_ROOT:
            assert params["brief_id"] == "brief"
            return [{"root_id": "idea"}]
        assert sql == _BRIEF_HISTORY and params["root_id"] == "idea"
        briefs = [self.brief]
        if self.newer:
            briefs.append(replace(self.brief, id="new", revision=2, supersedes_id="brief"))
        return [_serialize_persisted_idea_brief(brief) for brief in briefs]

    def project(self):
        return read_postgres_graph_provenance(self.fetch, owner_id="owner", assertion_id="ra")


def test_only_selected_current_section_and_public_metadata_no_citation_queries():
    snapshot = Snapshot()
    result = snapshot.project()
    assert snapshot.calls == [_GRAPH_NODES, _BRIEF_ROOT, _BRIEF_HISTORY]
    assert result["section"]["content"] == "Exact chapter"
    assert result["evidence"] == [{"id": "public", "polarity": "supports", "confidence": 0.8, "status": "active"}]
    assert all(text not in repr(result) for text in ("never return", "unrelated", "private"))


@pytest.mark.parametrize("case", ["foreign", "superseded", "removed", "old_brief", "different_idea", "malformed_chain", "duplicate"])
def test_hidden_or_outdated_edge_cannot_return_a_section(case):
    snapshot = Snapshot()
    if case == "foreign":
        snapshot.rows[2]["owner_id"] = "other"
    elif case == "superseded":
        snapshot.rows[2]["has_successor"] = True
    elif case == "removed":
        snapshot.rows[1]["has_successor"] = True
    elif case == "old_brief":
        snapshot.newer = True
    elif case == "different_idea":
        snapshot.brief = replace(snapshot.brief, based_on_idea_id="other")
    elif case == "malformed_chain":
        snapshot.rows[1]["supersedes_id"] = "unrelated"
    elif case == "duplicate":
        snapshot.rows.append(snapshot.rows[2].copy())
    with pytest.raises(GraphProvenanceNotFound):
        snapshot.project()
    if case not in {"old_brief", "different_idea"}:
        assert snapshot.calls == [_GRAPH_NODES]


def test_scalar_disagreement_never_releases_a_private_evidence_record():
    snapshot = Snapshot()
    snapshot.rows[3]["egress_policy"] = "local_only"
    assert snapshot.project()["evidence"] == []


@pytest.mark.parametrize("kind", ["idea", "asset", "relation_assertion", "brief"])
def test_private_context_cannot_disclose_the_report_through_a_visible_edge(kind):
    snapshot = Snapshot()
    if kind == "brief":
        snapshot.brief = replace(snapshot.brief, egress_policy="local_only")
    else:
        row = next(r for r in snapshot.rows if r["node_type"] == kind)
        row["egress_policy"] = "local_only"
        row["payload_json"] = json.dumps({**json.loads(row["payload_json"]), "egress_policy": "local_only"})
    with pytest.raises(GraphProvenanceNotFound):
        snapshot.project()


def test_proposal_without_external_evidence_still_opens_the_exact_report_section():
    snapshot = Snapshot()
    row = snapshot.rows[2]
    row["payload_json"] = json.dumps({**json.loads(row["payload_json"]), "evidence_ids": []})
    result = snapshot.project()
    assert result["section"]["content"] == "Exact chapter"
    assert result["evidence"] == []
