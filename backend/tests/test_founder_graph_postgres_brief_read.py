from __future__ import annotations

from dataclasses import replace
import json

import pytest

from nebula.founder_graph import EgressPolicy, Idea, Provenance, Status
from nebula.founder_graph_mcp import McpReadSurface
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_neo4j_idea_brief import _serialize_persisted_idea_brief
from nebula.founder_graph_postgres_brief_read import PostgresGraphBriefReadService
from nebula.founder_graph_postgres_read import PostgresHomeStore
from nebula.founder_graph_read import GraphReadNotFoundError, GraphReadUnavailableError
from nebula.idea_brief import SECTION_TITLES, IdeaBriefSection, IdeaBriefVersion


OWNER = "owner-brief-fixture"


def idea_row(value, *, element_id=None, depth=0):
    properties = node_properties(value)
    return {
        "element_id": element_id or f"archive:{value.id}",
        "labels": ["Idea"],
        "id": properties["id"], "owner_id": properties["owner_id"],
        "node_type": properties["node_type"], "status": properties["status"],
        "revision": properties["revision"], "supersedes_id": properties.get("supersedes_id"),
        "egress_policy": properties["egress_policy"], "payload_json": properties["payload_json"],
        "depth": depth,
    }


def brief_row(brief, *, root_id=None, owner=OWNER):
    record = _serialize_persisted_idea_brief(brief)
    return {
        "id": record["id"], "owner_id": owner, "node_type": record["node_type"],
        "revision": record["revision"],
        "idea_lineage_root_id": root_id or record["idea_lineage_root_id"],
        "supersedes_id": record["supersedes_id"], "payload_json": record["payload_json"],
    }


def brief_for(idea, *, root_id=None, based_on=None, identity="brief-one", revision=1,
              supersedes_id=None, egress="shareable", markdown=True, evidence_ids=("e1",)):
    sections = tuple(
        IdeaBriefSection(index=index, content=f"Stored section {index}", evidence_ids=evidence_ids if index == 0 else ())
        for index in range(8)
    )
    report = "\n\n".join(f"## {title}\n\nMarkdown section {index}" for index, title in enumerate(SECTION_TITLES)) if markdown else None
    return IdeaBriefVersion(
        id=identity, owner_id=OWNER, idea_lineage_root_id=root_id or idea.id,
        based_on_idea_id=based_on or idea.id, sections=sections, report_markdown=report,
        egress_policy=egress, revision=revision, supersedes_id=supersedes_id,
    )


def valid_citation_row():
    evidence = {
        "id": "e1", "owner_id": OWNER, "status": "active", "egress_policy": "shareable",
        "claim_id": "cl1", "content_chunk_id": "ch1", "source_revision_id": "rev1",
        "material_id": None, "excerpt": "", "locator": "chars:1-4",
        "char_start": 1, "char_end": 4, "content_hash": "hash1",
    }
    claim = {"id": "cl1", "owner_id": OWNER, "status": "active"}
    chunk = {"id": "ch1", "owner_id": OWNER, "status": "active", "source_revision_id": "rev1", "text_hash": "hash1"}
    revision = {"id": "rev1", "owner_id": OWNER, "status": "active", "egress_policy": "shareable", "source_id": "src1"}
    source = {
        "id": "src1", "owner_id": OWNER, "status": "active", "egress_policy": "shareable",
        "current_revision_id": "rev1", "title": "Current public source",
        "locator": "https://example.test/source",
    }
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


class FakePostgres:
    def __init__(self, family, briefs, citations=()):
        self.family = tuple(family)
        self.briefs = tuple(briefs)
        self.citations = tuple(citations)
        self.calls = []

    def __call__(self, sql, params):
        self.calls.append((sql, dict(params)))
        if "WITH RECURSIVE target AS" in sql:
            return self.family
        if "IdeaBriefVersion" in sql:
            return self.briefs
        if "WITH e AS" in sql:
            return self.citations
        raise AssertionError("unexpected query in synthetic test")


class BriefSurfaceReads:
    def __init__(self, service):
        self.fetch_idea_brief = service.fetch_idea_brief


def read_service(database):
    return PostgresGraphBriefReadService(database, owner_id=OWNER)


def test_current_brief_returns_eight_mcp_sections_markdown_metadata_and_valid_citation_ids():
    root = Idea(id="idea-root", owner_id=OWNER, title="Synthetic idea", status=Status.ACTIVE,
                egress_policy=EgressPolicy.SHAREABLE)
    current = root.revise(title="Current synthetic idea")
    brief = brief_for(current, root_id=root.id, based_on=current.id)
    database = FakePostgres(
        [idea_row(root, depth=1), idea_row(current)], [brief_row(brief)], [valid_citation_row()],
    )
    service = read_service(database)

    result = McpReadSurface(BriefSurfaceReads(service)).call(
        "fetch_idea_brief", {"idea_id": current.id}, owner_id=OWNER,
    )

    assert result["brief_id"] == brief.id
    assert result["idea_id"] == current.id
    assert result["origin"] is None
    assert result["report_projection"]["heading_status"] == "complete"
    assert len(result["sections"]) == len(SECTION_TITLES) == 8
    citation = {
        "url": "https://example.test/source", "title": "Current public source",
        "source_id": "src1", "evidence_id": "e1",
    }
    assert result["sections"][0] == {
        "index": 0, "title": SECTION_TITLES[0], "content": "Markdown section 0",
        "untrusted_text": "Markdown section 0",
        "evidence_ids": ["e1"], "citations": [citation],
    }
    assert result["brief_citations"] == [[citation], *([[]] * 7)]
    family_call = database.calls[0]
    assert "WITH RECURSIVE target AS" in family_call[0]
    assert family_call[1]["owner_id"] == OWNER and family_call[1]["node_id"] == current.id
    brief_call = next((sql, params) for sql, params in database.calls if "IdeaBriefVersion" in sql)
    assert brief_call[1] == {"owner_id": OWNER, "root_id": root.id, "row_limit": 501}
    assert "LIMIT %(row_limit)s" in brief_call[0]
    assert OWNER not in brief_call[0] and root.id not in brief_call[0]
    assert len([call for call in database.calls if "WITH e AS" in call[0]]) == 1
    call_kinds = [
        "family" if "WITH RECURSIVE target AS" in sql
        else "brief_history" if "IdeaBriefVersion" in sql
        else "citations" if "WITH e AS" in sql
        else "unexpected"
        for sql, _params in database.calls
    ]
    assert call_kinds == ["family", "brief_history", "citations"]


def test_brief_history_sorts_rows_before_selecting_latest_version():
    idea = Idea(id="idea-one", owner_id=OWNER, title="Synthetic idea", status=Status.ACTIVE,
                egress_policy=EgressPolicy.SHAREABLE)
    older = brief_for(idea, identity="brief-v1")
    latest = older.revise(change_reason="current wording")
    database = FakePostgres([idea_row(idea)], [brief_row(latest), brief_row(older)], [valid_citation_row()])

    result = read_service(database).fetch_idea_brief(idea.id, owner_id=OWNER)

    assert result["brief_id"] == latest.id


def test_stale_idea_revision_and_foreign_owner_are_indistinguishable_not_found():
    root = Idea(id="idea-root", owner_id=OWNER, title="Synthetic idea", status=Status.ACTIVE,
                egress_policy=EgressPolicy.SHAREABLE)
    current = root.revise(title="Current synthetic idea")
    brief = brief_for(current, root_id=root.id, based_on=current.id)
    database = FakePostgres([idea_row(root), idea_row(current)], [brief_row(brief)])
    service = read_service(database)

    with pytest.raises(GraphReadNotFoundError):
        service.fetch_idea_brief(root.id, owner_id=OWNER)
    before = len(database.calls)
    with pytest.raises(GraphReadNotFoundError):
        service.fetch_idea_brief(current.id, owner_id="other-owner")
    assert len(database.calls) == before


def test_private_current_idea_has_no_mcp_brief_existence_projection():
    idea = Idea(id="idea-private", owner_id=OWNER, title="Private idea", status=Status.ACTIVE,
                egress_policy=EgressPolicy.LOCAL_ONLY)
    database = FakePostgres([idea_row(idea)], [brief_row(brief_for(idea))])

    with pytest.raises(GraphReadNotFoundError):
        read_service(database).fetch_idea_brief(idea.id, owner_id=OWNER)


def test_foreign_idea_or_brief_rows_fail_closed():
    foreign_idea = Idea(id="idea-one", owner_id="other-owner", title="Other owner",
                        status=Status.ACTIVE, egress_policy=EgressPolicy.SHAREABLE)
    database = FakePostgres([idea_row(foreign_idea)], [])
    with pytest.raises(GraphReadNotFoundError):
        read_service(database).fetch_idea_brief(foreign_idea.id, owner_id=OWNER)

    idea = Idea(id="idea-one", owner_id=OWNER, title="Synthetic idea", status=Status.ACTIVE,
                egress_policy=EgressPolicy.SHAREABLE)
    brief = brief_for(idea)
    database = FakePostgres([idea_row(idea)], [brief_row(brief, owner="other-owner")])
    with pytest.raises(GraphReadNotFoundError):
        read_service(database).fetch_idea_brief(idea.id, owner_id=OWNER)


def test_latest_private_brief_does_not_fall_back_to_an_older_shareable_version():
    idea = Idea(id="idea-one", owner_id=OWNER, title="Synthetic idea", status=Status.ACTIVE,
                egress_policy=EgressPolicy.SHAREABLE)
    older = brief_for(idea)
    private = older.revise(egress_policy="local_only", change_reason="private latest")
    database = FakePostgres([idea_row(idea)], [brief_row(older), brief_row(private)])

    with pytest.raises(GraphReadNotFoundError):
        read_service(database).fetch_idea_brief(idea.id, owner_id=OWNER)


@pytest.mark.parametrize("invalid", ["wrong_root", "wrong_basis", "old_content_basis", "revision_gap"])
def test_brief_root_basis_and_history_mixing_fail_closed(invalid):
    idea = Idea(id="idea-root", owner_id=OWNER, title="Synthetic idea", status=Status.ACTIVE,
                egress_policy=EgressPolicy.SHAREABLE)
    idea_rows = [idea_row(idea)]
    if invalid == "wrong_root":
        brief = brief_for(idea, root_id="other-root")
        rows = [brief_row(brief, root_id="other-root")]
    elif invalid == "wrong_basis":
        brief = brief_for(idea, based_on="missing-idea")
        rows = [brief_row(brief)]
    elif invalid == "old_content_basis":
        current = idea.revise(description="Changed substance")
        idea_rows = [idea_row(idea, depth=1), idea_row(current)]
        brief = brief_for(idea, based_on=idea.id)
        rows = [brief_row(brief)]
    else:
        first = brief_for(idea)
        later = first.revise(change_reason="gap", sections=())
        later = replace(later, revision=3)
        rows = [brief_row(first), brief_row(later)]
    database = FakePostgres(idea_rows, rows)
    service = read_service(database)
    requested_id = current.id if invalid == "old_content_basis" else idea.id

    with pytest.raises(GraphReadNotFoundError):
        service.fetch_idea_brief(requested_id, owner_id=OWNER)
    if invalid == "old_content_basis":
        assert database.calls[0][1]["node_id"] == current.id
        assert any("IdeaBriefVersion" in sql for sql, _ in database.calls)
        assert not any("WITH e AS" in sql for sql, _ in database.calls)


def test_brief_history_limit_rejects_501_rows_before_decoding():
    idea = Idea(id="idea-one", owner_id=OWNER, title="Synthetic idea", status=Status.ACTIVE,
                egress_policy=EgressPolicy.SHAREABLE)
    database = FakePostgres([idea_row(idea)], [{}] * 501)

    with pytest.raises(GraphReadNotFoundError):
        read_service(database).fetch_idea_brief(idea.id, owner_id=OWNER)

    brief_query = next(sql for sql, _ in database.calls if "IdeaBriefVersion" in sql)
    assert "LIMIT %(row_limit)s" in brief_query
    assert next(params for sql, params in database.calls if "IdeaBriefVersion" in sql)["row_limit"] == 501


def test_archive_restore_reference_resolves_to_current_idea_for_existing_brief():
    root = Idea(id="idea-root", owner_id=OWNER, title="Synthetic idea", status=Status.ACTIVE,
                egress_policy=EgressPolicy.SHAREABLE)
    archived = replace(root, id="idea-archived", revision=1, supersedes_id=root.id,
        status=Status.ARCHIVED, provenance=Provenance(
            actor="local-owner", operation="archive_idea", target_id="idea-archived",
            source_id=root.id, idempotency_key="archive-idea",
        ))
    restored = replace(archived, id="idea-restored", revision=2, supersedes_id=archived.id,
        status=Status.ACTIVE, provenance=Provenance(
            actor="local-owner", operation="restore_idea", target_id="idea-restored",
            source_id=archived.id, idempotency_key="restore-idea",
        ))
    brief = brief_for(root, root_id=root.id, based_on=root.id, markdown=False, evidence_ids=())
    database = FakePostgres(
        [idea_row(root, depth=2), idea_row(archived, depth=1), idea_row(restored)], [brief_row(brief)],
    )

    result = read_service(database).fetch_idea_brief(restored.id, owner_id=OWNER)

    assert result["idea_id"] == restored.id
    assert result["sections"][0]["content"] == "Stored section 0"
    assert result["sections"][0]["evidence_ids"] == []
    assert "report_projection" not in result


def test_unverified_citation_drops_only_evidence_metadata_and_preserves_brief_body():
    idea = Idea(id="idea-one", owner_id=OWNER, title="Synthetic idea", status=Status.ACTIVE,
                egress_policy=EgressPolicy.SHAREABLE)
    brief = brief_for(idea)
    stale = valid_citation_row()
    lineage = json.loads(stale["lineages"][0]["source_payload_json"])
    lineage["current_revision_id"] = "older-revision"
    stale["lineages"][0]["source_payload_json"] = json.dumps(lineage)
    database = FakePostgres([idea_row(idea)], [brief_row(brief)], [stale])

    result = read_service(database).fetch_idea_brief(idea.id, owner_id=OWNER)

    assert result["sections"][0]["content"] == "Markdown section 0"
    assert result["sections"][0]["evidence_ids"] == []
    assert result["sections"][0]["citations"] == []


def test_citation_records_public_helper_preserves_ids_and_read_citations_keeps_legacy_projection():
    database = FakePostgres([], [], [valid_citation_row()])
    store = PostgresHomeStore(database)

    assert store.read_citation_records(OWNER, ["e1"]) == {
        "e1": {
            "url": "https://example.test/source", "title": "Current public source",
            "source_id": "src1", "evidence_id": "e1",
        },
    }
    assert store.read_citations(OWNER, ["e1"]) == {
        "e1": {"url": "https://example.test/source", "title": "Current public source"},
    }


def test_database_failures_are_unavailable_without_driver_details():
    def fail(_sql, _params):
        raise RuntimeError("synthetic database credential detail")

    with pytest.raises(GraphReadUnavailableError) as error:
        PostgresGraphBriefReadService(fail, owner_id=OWNER).fetch_idea_brief("idea-one", owner_id=OWNER)
    assert "synthetic database credential detail" not in str(error.value)
