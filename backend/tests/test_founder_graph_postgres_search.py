from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import replace

import pytest

from nebula.founder_graph import (
    Claim,
    EgressPolicy,
    Evidence,
    Facet,
    Idea,
    NodeType,
    RelationAssertion,
    RelationType,
    Relationship,
    Source,
    SourceRevision,
    Status,
)
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_mcp_read import _FETCH_MANY_TARGETS, _MAX_FAMILY_DEPTH, _MAX_FAMILY_ROWS
from nebula.founder_graph_postgres_search import (
    PostgresGraphSearchPort,
    _FETCH_FAMILY,
    _decode_node,
    _READ_ASSERTION_FAMILIES,
    _READ_NEIGHBORHOOD_EDGES,
    _READ_NODE_FAMILIES,
    _READ_NODE_ROWS,
    _SEARCH_CANDIDATES,
    _EXACT_TITLE_CANDIDATES,
    _record,
    _record_from_row,
    _validate_revision_family_depth,
    public_search_hash,
    public_search_text,
)
from nebula.founder_graph_read import (
    GraphReadError,
    GraphReadNotFoundError,
    GraphReadService,
    GraphReadUnavailableError,
)


OWNER = "owner-search-fixture"


def test_runtime_can_inject_the_accepted_japanese_word_query_before_sql():
    calls = []
    def fetch(sql, params):
        calls.append((sql, params))
        return ()
    port = PostgresGraphSearchPort(fetch, owner_id=OWNER,
        query_tokenizer=lambda query: '"福島" OR "小さく" OR "創業"')
    prepared = port.prepare_search("福島で小さく創業したい", owner_id=OWNER, embedding=[0.0] * 1024)
    assert prepared.page.hits == ()
    assert calls[0][1]["query"] == '"福島" OR "小さく" OR "創業"'


def _stored_node(node: Idea | Source | SourceRevision, element_id: str | None = None) -> dict:
    identity = element_id or f"archive:{node.id}"
    return {
        "element_id": identity,
        "record": {
            "element_id": identity,
            "record_type": "node",
            "labels": [type(node).__name__],
            "properties": node_properties(node),
        },
    }


def _fetch_family_row(node: Idea, element_id: str) -> dict:
    properties = node_properties(node)
    return {
        "element_id": element_id,
        "labels": ["Idea"],
        "id": properties["id"],
        "owner_id": properties["owner_id"],
        "node_type": properties["node_type"],
        "status": properties["status"],
        "revision": properties["revision"],
        "supersedes_id": properties.get("supersedes_id"),
        "egress_policy": properties["egress_policy"],
        "payload_json": properties["payload_json"],
        "depth": 0,
    }


def _stored_edge(source: Idea, target: Idea) -> dict:
    element_id = f"archive:edge:{source.id}:{target.id}"
    return {
        "edge_element_id": element_id,
        "source_element_id": f"archive:{source.id}",
        "target_element_id": f"archive:{target.id}",
        "edge_record": {
            "element_id": element_id,
            "record_type": "relationship",
            "type": RelationType.DERIVED_FROM.value,
            "start_node_element_id": f"archive:{source.id}",
            "end_node_element_id": f"archive:{target.id}",
            "properties": {
                "id": element_id,
                "owner_id": OWNER,
                "status": "proposed",
                "confidence": 0.8,
                "evidence_ids_json": "[]",
                "expires_at": None,
            },
        },
        "source_record": _stored_node(source)["record"],
        "target_record": _stored_node(target)["record"],
    }


class _SyntheticTransaction:
    def __init__(self, nodes: tuple[Idea, ...], edges: tuple[dict, ...], seed_id: str):
        self.nodes = {node.id: node for node in nodes}
        self.rows = {node.id: _stored_node(node) for node in nodes}
        self.edges = edges
        self.seed_id = seed_id
        self.candidate_rows: list[dict] = []
        self.calls: list[tuple[str, dict]] = []
        self.port = PostgresGraphSearchPort(self.fetch, owner_id=OWNER)
        seed_view = self.port._fetcher.fetch(seed_id, owner_id=OWNER)
        search_text = public_search_text(seed_view)
        self.candidate_rows.append({
            "owner_id": OWNER,
            "element_id": f"archive:{seed_id}",
            "node_id": seed_id,
            "node_type": seed_view.node_type,
            "search_text": search_text,
            "document_hash": public_search_hash(seed_view),
            "egress_policy": EgressPolicy.SHAREABLE.value,
            "is_current": True,
            "deleted": False,
            "model_id": "@cf/baai/bge-m3",
            "score": 0.03,
        })

    def fetch(self, sql: str, params: Mapping[str, object]):
        parameters = dict(params)
        self.calls.append((sql, parameters))
        if sql == _EXACT_TITLE_CANDIDATES:
            candidate_window = sorted(
                self.candidate_rows,
                key=lambda row: (-float(row["score"]), row["node_id"]),
            )[:parameters["candidate_limit"]]
            matches = []
            for row in candidate_window:
                view = self.port._fetcher.fetch(row["node_id"], owner_id=OWNER)
                projection = self.port._mcp_reads._project_view(view)
                if projection is not None and projection["title"] == parameters["title"]:
                    matches.append({**row, "lexical_candidate_count": len(candidate_window)})
            return sorted(matches, key=lambda row: row["node_id"])[:2]
        if sql == _SEARCH_CANDIDATES:
            return list(self.candidate_rows)
        if sql == _FETCH_MANY_TARGETS:
            return [
                {"seed_id": key, **_fetch_family_row(self.nodes[key], self.rows[key]["element_id"])}
                for key in parameters["node_ids"] if key in self.nodes
            ]
        if sql == _FETCH_FAMILY:
            node = self.nodes.get(parameters["node_id"])
            return [] if node is None else [_fetch_family_row(node, self.rows[node.id]["element_id"])]
        if sql == _READ_NODE_ROWS:
            return [self.rows[node_id] for node_id in parameters["node_ids"] if node_id in self.rows]
        if sql == _READ_NODE_FAMILIES:
            return [
                {**self.rows[node_id], "depth": 0}
                for node_id in parameters["node_ids"] if node_id in self.rows
            ]
        if sql == _READ_NEIGHBORHOOD_EDGES:
            requested = set(parameters["node_ids"])
            return [
                edge for edge in self.edges
                if edge["source_record"]["properties"]["id"] in requested
                or edge["target_record"]["properties"]["id"] in requested
            ]
        if sql == _READ_ASSERTION_FAMILIES:
            return []
        raise AssertionError(f"unexpected synthetic SQL: {sql[:80]}")


def _nodes() -> tuple[Idea, Idea, Idea]:
    return (
        Idea(owner_id=OWNER, id="seed", title="Founder seed", egress_policy=EgressPolicy.SHAREABLE),
        Idea(owner_id=OWNER, id="middle", title="Bridge idea", egress_policy=EgressPolicy.SHAREABLE),
        Idea(owner_id=OWNER, id="leaf", title="Related idea", egress_policy=EgressPolicy.SHAREABLE),
    )


def test_fetch_grounded_assertion_checks_both_endpoints_and_the_current_brief(monkeypatch):
    from test_founder_graph_relation_assertion_write import _setup

    _, original_idea, original_claim, _, brief, original_assertion = _setup()
    idea = replace(original_idea, owner_id=OWNER)
    claim = replace(original_claim, owner_id=OWNER)
    quote = "Markdown section 1"
    start = brief.report_markdown.index(quote)
    brief = replace(brief, owner_id=OWNER)
    assertion = replace(
        original_assertion, owner_id=OWNER, status="proposed", basis="brief_hypothesis",
        evidence_ids=(), based_on_brief_revision=brief.revision,
        based_on_brief_quote_start=start, based_on_brief_quote_end=start + len(quote),
    )
    edges = []
    for endpoint, label in ((idea, "ASSERTS_FROM"), (claim, "ASSERTS_TO")):
        edge = _stored_edge(assertion, endpoint)
        edge["edge_record"]["type"] = label
        edges.append(edge)
    tx = _SyntheticTransaction((idea, claim, assertion), tuple(edges), idea.id)
    monkeypatch.setattr(tx.port._briefs, "_read_brief_history", lambda owner, root: (brief,))
    step = tx.port.fetch_relation_assertion(assertion.id, owner_id=OWNER)
    assert (step.source_id, step.target_id, step.support_quote) == (idea.id, claim.id, quote)
    assert (step.status, step.basis) == ("proposed", "brief_hypothesis")
    for key, owner in ((assertion.id, "foreign"), ("missing", OWNER), (idea.id, OWNER)):
        with pytest.raises(GraphReadNotFoundError):
            tx.port.fetch_relation_assertion(key, owner_id=owner)
    tx.rows[claim.id] = _stored_node(replace(claim, egress_policy=EgressPolicy.LOCAL_ONLY))
    with pytest.raises(GraphReadNotFoundError):
        tx.port.fetch_relation_assertion(assertion.id, owner_id=OWNER)
    tx.rows[claim.id] = _stored_node(claim)
    edges[0]["edge_record"]["start_node_element_id"] = "unrelated"
    with pytest.raises(GraphReadNotFoundError):
        tx.port.fetch_relation_assertion(assertion.id, owner_id=OWNER)


def test_shared_facet_is_reachable_from_an_idea_beside_legacy_report_history(monkeypatch):
    from nebula.idea_brief import IdeaBriefSection, IdeaBriefVersion

    idea = _nodes()[0]
    facet = Facet(owner_id=OWNER, namespace="market", value="Synthetic term", egress_policy=EgressPolicy.SHAREABLE)
    brief = IdeaBriefVersion(
        owner_id=OWNER, idea_lineage_root_id=idea.id, based_on_idea_id=idea.id,
        egress_policy="shareable", sections=(IdeaBriefSection(index=2, content="Synthetic market"),),
    )
    assertion = RelationAssertion(
        owner_id=OWNER, source_id=idea.id, target_id=facet.id, source_kind=NodeType.IDEA,
        target_kind=NodeType.FACET, predicate=RelationType.CLASSIFIED_AS, assertion_family_id="facet-family",
        basis="brief_hypothesis", based_on_brief_id=brief.id, based_on_brief_section_index=2,
        egress_policy=EgressPolicy.SHAREABLE,
    )
    edges = [_stored_edge(assertion, idea), _stored_edge(assertion, facet), _stored_edge(idea, facet)]
    for edge, kind in zip(edges, ("ASSERTS_FROM", "ASSERTS_TO", "HAS_REVISION")):
        edge["edge_record"]["type"] = kind
    legacy = edges[-1]
    legacy["target_record"] = {
        "element_id": brief.id, "record_type": "node", "labels": ["IdeaBriefVersion"],
        "properties": {"id": brief.id, "owner_id": OWNER},
    }
    legacy["edge_record"]["end_node_element_id"] = legacy["target_element_id"] = brief.id
    tx = _SyntheticTransaction((idea, facet, assertion), tuple(edges), idea.id)
    monkeypatch.setattr(tx.port._briefs, "_read_brief_history", lambda owner, root: (brief,))

    page = tx.port.prepare_search("Synthetic", owner_id=OWNER, embedding=[0.0] * 1024, limit=10).page
    assert [hit.node.id for hit in page.hits] == [idea.id, facet.id]
    assert page.hits[1].path == (idea.id, "CLASSIFIED_AS", facet.id)


def test_legacy_evidence_does_not_hide_a_valid_claim_or_authorize_its_relationship():
    idea = _nodes()[0]
    claim = Claim(owner_id=OWNER, text="Synthetic need", confidence=0.8, egress_policy=EgressPolicy.SHAREABLE)
    proof = Evidence(owner_id=OWNER, material_id="legacy", claim_id=claim.id, egress_policy=EgressPolicy.SHAREABLE)
    assertion = RelationAssertion(
        owner_id=OWNER, source_id=idea.id, target_id=claim.id, source_kind=NodeType.IDEA,
        target_kind=NodeType.CLAIM, predicate=RelationType.ADDRESSES, assertion_family_id="legacy-family",
        evidence_ids=(proof.id,), egress_policy=EgressPolicy.SHAREABLE,
    )
    edges = [_stored_edge(assertion, idea), _stored_edge(assertion, claim), _stored_edge(assertion, proof)]
    for edge, kind in zip(edges, ("ASSERTS_FROM", "ASSERTS_TO", "EVIDENCED_BY")):
        edge["edge_record"]["type"] = kind
    tx = _SyntheticTransaction((idea, claim, assertion, proof), tuple(edges), claim.id)
    props = tx.rows[proof.id]["record"]["properties"]
    payload = json.loads(props["payload_json"])
    for key in ("char_start", "char_end", "content_chunk_id"):
        payload.pop(key)
    payload.update(material_id=None, source_revision_id="old-version", chunk_id="old-chunk")
    props["payload_json"] = json.dumps(payload)
    edges[-1]["target_record"] = tx.rows[proof.id]["record"]

    page = tx.port.prepare_search("Synthetic need", owner_id=OWNER, embedding=[0.0] * 1024, limit=10).page
    assert [hit.node.id for hit in page.hits] == [claim.id]
    assert not page.hits[0].relation_path and not page.hits[0].evidence_ids
    with pytest.raises(GraphReadNotFoundError):
        tx.port.fetch_relation_assertion(assertion.id, owner_id=OWNER)
    with pytest.raises(GraphReadNotFoundError):
        tx.port._hydrate_ids((proof.id,), OWNER)


def test_prepare_expands_hybrid_seed_with_the_shared_two_hop_projection() -> None:
    nodes = _nodes()
    edges = (_stored_edge(nodes[0], nodes[1]), _stored_edge(nodes[1], nodes[2]))
    tx = _SyntheticTransaction(nodes, edges, nodes[0].id)
    prepared = tx.port.prepare_search(
        "Founder seed", owner_id=OWNER, embedding=[0.0] * 1024, limit=10,
    )

    assert [hit.node.id for hit in prepared.page.hits] == ["seed", "middle", "leaf"]
    assert prepared.page.hits[1].path == ("seed", RelationType.DERIVED_FROM.value, "middle")
    assert prepared.page.hits[2].path == (
        "seed", RelationType.DERIVED_FROM.value, "middle",
        RelationType.DERIVED_FROM.value, "leaf",
    )
    assert [step.to_id for step in prepared.page.hits[2].relation_path] == ["middle", "leaf"]
    assert all("owner_id" not in context and "egress_policy" not in context for context in prepared.rerank_contexts)
    assert all("provenance" not in context for context in prepared.rerank_contexts)
    candidate_call = next(params for sql, params in tx.calls if "search_candidates" in sql)
    assert candidate_call["owner_id"] == OWNER
    assert candidate_call["query"] == '"Founder" OR "seed"'
    assert tx.calls and all("%(owner_id)s" in sql or "search_candidates" in sql for sql, _ in tx.calls)


def test_exact_title_continuation_keeps_the_exact_node_as_an_expansion_seed():
    seed, middle, leaf = _nodes()
    tx = _SyntheticTransaction(
        (seed, middle, leaf),
        (_stored_edge(seed, middle), _stored_edge(middle, leaf)),
        seed.id,
    )
    tx.candidate_rows.clear()
    with pytest.raises(GraphReadError, match="suppressed from visible results"):
        tx.port.prepare_search(
            "Founder seed", owner_id=OWNER, embedding=[0.0] * 1024,
            limit=10, cursor="0", expansion_seed_ids=(seed.id,),
        )

    prepared = tx.port.prepare_search(
        "Founder seed", owner_id=OWNER, embedding=[0.0] * 1024,
        limit=10, cursor="0", timeout_ms=1_000,
        exclude_result_ids=(seed.id,),
        expansion_seed_ids=(seed.id,),
    )
    page = tx.port.finish_search(prepared, rerank_scores=(0.9, 0.2))

    assert prepared.candidate_rows == ()
    assert prepared.expansion_seed_ids == (seed.id,)
    assert [hit.node.id for hit in page.hits] == [middle.id, leaf.id]
    assert page.hits[0].path == (seed.id, RelationType.DERIVED_FROM.value, middle.id)


def test_exact_title_fast_path_requires_one_current_shareable_canonical_match():
    assert "with lexical_candidates as materialized" in _EXACT_TITLE_CANDIDATES
    assert "limit %(candidate_limit)s" in _EXACT_TITLE_CANDIDATES
    assert "candidate_window as materialized" in _EXACT_TITLE_CANDIDATES
    assert "lexical_candidate_count" in _EXACT_TITLE_CANDIDATES
    assert "pg_input_is_valid" in _EXACT_TITLE_CANDIDATES
    assert "else '{}'::jsonb" in _EXACT_TITLE_CANDIDATES
    assert "node.payload->>'title'" in _EXACT_TITLE_CANDIDATES
    assert "node.p->>'title'" not in _EXACT_TITLE_CANDIDATES

    idea = Idea(
        owner_id=OWNER, id="exact-title", title="福島で小さく創業する",
        summary="Synthetic exact title fixture", egress_policy=EgressPolicy.SHAREABLE,
    )
    tx = _SyntheticTransaction((idea,), (), idea.id)

    matched = tx.port.exact_title_match(
        idea.title, owner_id=OWNER, lexical_query='"福島" OR "創業"',
    )

    assert matched is not None
    assert matched.id == idea.id
    assert matched.title == idea.title
    exact_call = next(params for sql, params in tx.calls if sql == _EXACT_TITLE_CANDIDATES)
    assert exact_call == {
        "owner_id": OWNER,
        "title": idea.title,
        "query": '"福島" OR "創業"',
        "candidate_limit": 51,
    }
    assert not any(sql == _SEARCH_CANDIDATES for sql, _params in tx.calls)


def test_exact_title_fast_path_falls_back_when_bounded_lexical_window_is_saturated():
    exact = Idea(
        owner_id=OWNER, id="000-saturated-exact", title="Synthetic unique title",
        egress_policy=EgressPolicy.SHAREABLE,
    )
    unrelated = tuple(
        Idea(
            owner_id=OWNER, id=f"lexical-{index:02d}", title=f"Synthetic unrelated {index:02d}",
            egress_policy=EgressPolicy.SHAREABLE,
        )
        for index in range(50)
    )
    tx = _SyntheticTransaction((exact, *unrelated), (), exact.id)
    for node in unrelated:
        view = tx.port._fetcher.fetch(node.id, owner_id=OWNER)
        tx.candidate_rows.append({
            "owner_id": OWNER,
            "element_id": f"archive:{node.id}",
            "node_id": node.id,
            "node_type": view.node_type,
            "search_text": public_search_text(view),
            "document_hash": public_search_hash(view),
            "egress_policy": EgressPolicy.SHAREABLE.value,
            "is_current": True,
            "deleted": False,
            "model_id": "@cf/baai/bge-m3",
            "score": 0.03,
        })

    overflow_candidate = tx.candidate_rows.pop()
    unique = tx.port.exact_title_match(
        exact.title, owner_id=OWNER, lexical_query='"Synthetic"',
    )
    assert unique is not None
    assert unique.id == exact.id

    tx.candidate_rows.append(overflow_candidate)
    tx.calls.clear()
    assert tx.port.exact_title_match(
        exact.title, owner_id=OWNER, lexical_query='"Synthetic"',
    ) is None
    assert not any(sql == _FETCH_MANY_TARGETS for sql, _params in tx.calls)


def test_exact_title_fast_path_falls_back_for_ambiguous_or_stale_matches():
    first = Idea(
        owner_id=OWNER, id="exact-a", title="Synthetic shared title",
        egress_policy=EgressPolicy.SHAREABLE,
    )
    second = Idea(
        owner_id=OWNER, id="exact-b", title="Synthetic shared title",
        egress_policy=EgressPolicy.SHAREABLE,
    )
    ambiguous = _SyntheticTransaction((first, second), (), first.id)
    second_view = ambiguous.port._fetcher.fetch(second.id, owner_id=OWNER)
    second_text = public_search_text(second_view)
    ambiguous.candidate_rows.append({
        "owner_id": OWNER,
        "element_id": f"archive:{second.id}",
        "node_id": second.id,
        "node_type": second_view.node_type,
        "search_text": second_text,
        "document_hash": public_search_hash(second_view),
        "egress_policy": EgressPolicy.SHAREABLE.value,
        "is_current": True,
        "deleted": False,
        "model_id": "@cf/baai/bge-m3",
        "score": 0.03,
    })
    ambiguous.rows[second.id] = _stored_node(second)
    ambiguous.nodes[second.id] = second

    assert ambiguous.port.exact_title_match(
        first.title, owner_id=OWNER, lexical_query='"Synthetic"',
    ) is None
    assert not any(sql == _FETCH_MANY_TARGETS for sql, _params in ambiguous.calls)

    stale = _SyntheticTransaction((first,), (), first.id)
    stale.candidate_rows[0]["search_text"] = "stale old title"
    stale.candidate_rows[0]["document_hash"] = hashlib.sha256(b"stale old title").hexdigest()

    assert stale.port.exact_title_match(
        first.title, owner_id=OWNER, lexical_query='"Synthetic"',
    ) is None


def test_internal_structural_edges_are_excluded_from_neighborhood_expansion() -> None:
    nodes = _nodes()[:2]
    edge = _stored_edge(nodes[0], nodes[1])
    edge["edge_record"]["type"] = "HAS_CHUNK"
    edge["edge_record"]["properties"]["owner_id"] = "another-owner"
    foreign_tx = _SyntheticTransaction(nodes, (edge,), nodes[0].id)
    candidates = foreign_tx.port._validated_candidates(foreign_tx.candidate_rows, OWNER)

    foreign_snapshot, foreign_views, _ = foreign_tx.port._hydrate_snapshot(candidates, OWNER)

    assert foreign_snapshot.structural_edges == ()
    assert nodes[1].id not in foreign_views

    legacy_edge = _stored_edge(nodes[0], nodes[1])
    legacy_edge["edge_record"]["type"] = "HAS_CHUNK"
    legacy_edge["edge_record"]["properties"].pop("owner_id")
    legacy_tx = _SyntheticTransaction(nodes, (legacy_edge,), nodes[0].id)
    legacy_candidates = legacy_tx.port._validated_candidates(legacy_tx.candidate_rows, OWNER)
    legacy_snapshot, legacy_views, _ = legacy_tx.port._hydrate_snapshot(legacy_candidates, OWNER)

    assert legacy_snapshot.structural_edges == ()
    assert nodes[1].id not in legacy_views
    neighborhood_calls = [params for sql, params in legacy_tx.calls if sql == _READ_NEIGHBORHOOD_EDGES]
    assert neighborhood_calls
    assert all("HAS_CHUNK" not in params["edge_types"] for params in neighborhood_calls)


def test_search_retains_hidden_revision_for_current_checks_without_returning_it() -> None:
    old = Idea(
        owner_id=OWNER, id="old-revision", title="Synthetic old idea",
        revision=1, status=Status.SUPERSEDED, egress_policy=EgressPolicy.SHAREABLE,
    )
    current = Idea(
        owner_id=OWNER, id="current-revision", title="Synthetic current idea",
        revision=2, supersedes_id=old.id, egress_policy=EgressPolicy.SHAREABLE,
    )
    rows = {node.id: _stored_node(node) for node in (old, current)}
    family_rows = [
        {**rows[node.id], "depth": 0} for node in (old, current)
    ]

    def fetch(sql, params):
        if sql == _FETCH_FAMILY:
            node_id = params["node_id"]
            if node_id not in rows:
                return []
            return [
                _fetch_family_row(node, rows[node.id]["element_id"])
                for node in (old, current)
            ]
        if sql == _READ_NODE_ROWS:
            return [rows[node_id] for node_id in params["node_ids"] if node_id in rows]
        if sql == _READ_NODE_FAMILIES:
            requested = set(params["node_ids"])
            return family_rows if requested.intersection({old.id, current.id}) else []
        if sql in {_READ_NEIGHBORHOOD_EDGES, _READ_ASSERTION_FAMILIES}:
            return []
        raise AssertionError(f"unexpected synthetic SQL: {sql[:80]}")

    port = PostgresGraphSearchPort(fetch, owner_id=OWNER)
    old_record = _record(rows[old.id]["record"], expected_type="node", element_id=rows[old.id]["element_id"])
    with pytest.raises(GraphReadNotFoundError):
        _decode_node(old_record, OWNER)
    decoded_old, old_view = _decode_node(old_record, OWNER, allow_noncurrent_history=True)
    assert decoded_old.id == old.id
    assert old_view is None

    current_view = port._fetcher.fetch(current.id, owner_id=OWNER)
    snapshot, node_views, result_ids = port._hydrate_snapshot(
        (({"node_id": current.id}, current_view),), OWNER,
    )
    assert {node.id for node in snapshot.nodes} == {old.id, current.id}
    assert set(node_views) == {current.id}
    assert result_ids == {current.id}

    page = GraphReadService.expand_ranked_candidates(
        snapshot, candidate_scores={current.id: 1.0}, owner_id=OWNER,
        node_views=node_views, result_node_ids=result_ids,
    )
    assert [hit.node.id for hit in page.hits] == [current.id]


def test_source_proof_hydration_still_loads_required_internal_edges() -> None:
    revision = SourceRevision(
        owner_id=OWNER, id="proof-revision", source_id="proof-source",
        content="Synthetic source text", egress_policy=EgressPolicy.SHAREABLE,
    )
    source = Source(
        owner_id=OWNER, id="proof-source", title="Synthetic source",
        current_revision_id=revision.id, egress_policy=EgressPolicy.SHAREABLE,
    )
    rows = {node.id: _stored_node(node) for node in (source, revision)}
    edge_id = "archive:edge:proof-source:has-revision"
    internal_edge = {
        "edge_element_id": edge_id,
        "source_element_id": rows[source.id]["element_id"],
        "target_element_id": rows[revision.id]["element_id"],
        "edge_record": {
            "element_id": edge_id,
            "record_type": "relationship",
            "type": "HAS_SOURCE_REVISION",
            "start_node_element_id": rows[source.id]["element_id"],
            "end_node_element_id": rows[revision.id]["element_id"],
            "properties": {"id": edge_id, "owner_id": OWNER, "status": "proposed"},
        },
        "source_record": rows[source.id]["record"],
        "target_record": rows[revision.id]["record"],
    }
    edge_calls: list[dict] = []

    def fetch(sql, params):
        if sql == _READ_NODE_ROWS:
            return [rows[node_id] for node_id in params["node_ids"] if node_id in rows]
        if sql == _READ_NODE_FAMILIES:
            return []
        if sql == _READ_NEIGHBORHOOD_EDGES:
            edge_calls.append(dict(params))
            return (
                [internal_edge]
                if "HAS_SOURCE_REVISION" in params["edge_types"]
                and set(params["node_ids"]).intersection({source.id, revision.id})
                else []
            )
        if sql == _READ_ASSERTION_FAMILIES:
            return []
        raise AssertionError(f"unexpected synthetic SQL: {sql[:80]}")

    port = PostgresGraphSearchPort(fetch, owner_id=OWNER)
    snapshot, _node_views, _result_ids = port._hydrate_snapshot(
        (({"node_id": revision.id}, None),), OWNER,
    )

    assert len(edge_calls) == 2
    assert "HAS_SOURCE_REVISION" not in edge_calls[0]["edge_types"]
    assert "HAS_SOURCE_REVISION" in edge_calls[1]["edge_types"]
    assert snapshot.structural_edges == ((source.id, "HAS_SOURCE_REVISION", revision.id),)


def test_untyped_endpoint_drops_only_its_path_and_keeps_valid_search_results() -> None:
    seed, related = _nodes()[:2]
    bad_edge = _stored_edge(seed, related)
    bad_edge_id = "archive:edge:seed:untyped"
    bad_endpoint_id = "archive:internal:untyped"
    bad_endpoint = {
        "element_id": bad_endpoint_id,
        "record_type": "node",
        "labels": ["FounderGraphJob"],
        "properties": {
            "id": "untyped-internal-record",
            "owner_id": OWNER,
            "node_type": "founder_graph_job",
            "status": "active",
            "egress_policy": "shareable",
            "revision": 0,
            "payload_json": json.dumps({
                "id": "untyped-internal-record", "owner_id": OWNER,
                "node_type": "founder_graph_job", "status": "active",
                "egress_policy": "shareable", "revision": 0,
            }),
        },
    }
    bad_edge["edge_element_id"] = bad_edge_id
    bad_edge["target_element_id"] = bad_endpoint_id
    bad_edge["target_record"] = bad_endpoint
    bad_edge["edge_record"].update({
        "element_id": bad_edge_id,
        "type": RelationType.USES_SKILL.value,
        "end_node_element_id": bad_endpoint_id,
    })
    bad_edge["edge_record"]["properties"]["id"] = bad_edge_id
    bad_edge["edge_record"]["start_node_element_id"] = bad_edge["source_element_id"]

    valid_edge = _stored_edge(seed, related)
    tx = _SyntheticTransaction((seed, related), (valid_edge, bad_edge), seed.id)
    candidates = tx.port._validated_candidates(tx.candidate_rows, OWNER)
    snapshot, node_views, result_ids = tx.port._hydrate_snapshot(candidates, OWNER)

    page = GraphReadService.expand_ranked_candidates(
        snapshot,
        candidate_scores={seed.id: tx.candidate_rows[0]["score"]},
        owner_id=OWNER,
        node_views=node_views,
        result_node_ids=result_ids,
    )
    assert [hit.node.id for hit in page.hits] == [seed.id, related.id]
    assert all(
        bad_endpoint["properties"]["id"] not in params["node_ids"]
        for sql, params in tx.calls if sql == _READ_NODE_ROWS
    )
    assert bad_endpoint["properties"]["id"] not in {node.id for node in snapshot.nodes}


def test_foreign_semantic_edge_does_not_traverse_to_its_target() -> None:
    nodes = _nodes()[:2]
    edge = _stored_edge(nodes[0], nodes[1])
    edge["edge_record"]["properties"]["owner_id"] = "another-owner"
    tx = _SyntheticTransaction(nodes, (edge,), nodes[0].id)
    candidates = tx.port._validated_candidates(tx.candidate_rows, OWNER)

    _snapshot, node_views, _ = tx.port._hydrate_snapshot(candidates, OWNER)

    assert set(node_views) == {nodes[0].id}
    node_reads = [params["node_ids"] for sql, params in tx.calls if sql == _READ_NODE_ROWS]
    assert all(nodes[1].id not in ids for ids in node_reads)


def test_finish_search_discards_rerank_if_current_projection_changed() -> None:
    original = _nodes()[0]
    tx = _SyntheticTransaction((original,), (), original.id)
    prepared = tx.port.prepare_search("Founder", owner_id=OWNER, embedding=[0.0] * 1024)
    tx.nodes[original.id] = Idea(
        owner_id=OWNER, id=original.id, title="Changed after prepare",
        egress_policy=EgressPolicy.SHAREABLE,
    )
    tx.rows[original.id] = _stored_node(tx.nodes[original.id])

    result = tx.port.finish_search(prepared, rerank_scores=[100.0])

    assert result.hits == ()
    assert result.next_cursor is None


def test_private_candidate_projection_is_never_prepared_for_reranking() -> None:
    private = Idea(
        owner_id=OWNER, id="private", title="synthetic private material",
        egress_policy=EgressPolicy.LOCAL_ONLY,
    )
    tx = _SyntheticTransaction.__new__(_SyntheticTransaction)
    tx.nodes = {private.id: private}
    tx.rows = {private.id: _stored_node(private)}
    tx.edges = ()
    tx.seed_id = private.id
    tx.calls = []
    tx.port = PostgresGraphSearchPort(tx.fetch, owner_id=OWNER)
    tx.candidate_rows = [{
        "owner_id": OWNER, "element_id": f"archive:{private.id}", "node_id": private.id,
        "node_type": NodeType.IDEA.value, "search_text": private.title,
        "document_hash": hashlib.sha256(private.title.encode()).hexdigest(),
        "egress_policy": EgressPolicy.SHAREABLE.value, "is_current": True,
        "deleted": False, "model_id": "@cf/baai/bge-m3", "score": 0.03,
    }]

    prepared = tx.port.prepare_search("private", owner_id=OWNER, embedding=[0.0] * 1024)

    assert prepared.page.hits == ()
    assert prepared.rerank_contexts == ()
    assert all("synthetic private material" not in context for context in prepared.rerank_contexts)


def test_invalid_owner_embedding_and_candidate_metadata_fail_closed() -> None:
    tx = _SyntheticTransaction((_nodes()[0],), (), "seed")
    with pytest.raises(GraphReadNotFoundError):
        tx.port.prepare_search("query", owner_id="other-owner", embedding=[0.0] * 1024)
    with pytest.raises(GraphReadError):
        tx.port.prepare_search("query", owner_id=OWNER, embedding=[float("nan")] * 1024)

    tx.candidate_rows[0] = {**tx.candidate_rows[0], "score": 0.0}
    with pytest.raises(GraphReadUnavailableError):
        tx.port.prepare_search("query", owner_id=OWNER, embedding=[0.0] * 1024)


def test_sync_search_rejects_wrong_owner_and_malformed_query_before_model_or_database() -> None:
    class CountingModels:
        def __init__(self):
            self.embed_calls = []
            self.rerank_calls = []

        def embed_query(self, text):
            self.embed_calls.append(text)
            return [0.0] * 1024

        def rerank(self, query, candidates):
            self.rerank_calls.append((query, tuple(candidates)))
            return []

    models = CountingModels()
    database_calls = []

    def fetch(sql, params):
        database_calls.append((sql, params))
        return ()

    port = PostgresGraphSearchPort(fetch, owner_id=OWNER, search_models=models)
    with pytest.raises(GraphReadNotFoundError):
        port.search("query", owner_id="another-owner")
    with pytest.raises(GraphReadError):
        port.search("   ", owner_id=OWNER)

    assert models.embed_calls == []
    assert models.rerank_calls == []
    assert database_calls == []


def test_search_hydration_uses_indexed_stable_id_lookups_and_deduplicated_edge_ids() -> None:
    node_sql = " ".join(_READ_NODE_ROWS.split()).lower()
    family_sql = " ".join(_READ_NODE_FAMILIES.split()).lower()
    edge_sql = " ".join(_READ_NEIGHBORHOOD_EDGES.split()).lower()

    assert "from nebula_graph.base_nodes b" in node_sql
    assert "b.record->'properties'->>'owner_id' = %(owner_id)s" in node_sql
    assert "b.record->'properties'->>'id' = any(%(node_ids)s::text[])" in node_sql
    assert "join nebula_graph.read_nodes current on current.element_id = target.element_id" in node_sql

    assert "family(element_id) as" in family_sql
    assert "union all" not in family_sql
    assert "family_ids as materialized" in family_sql
    assert "select element_id from family limit %(row_limit)s" in family_sql
    assert "('idea', 'asset', 'person')" in family_sql
    assert "family.path" not in family_sql

    family_projection = family_sql.split("), target as materialized", 1)[0]
    recursive_expansion = family_sql.split(", family(element_id) as", 1)[1].split(
        "), family_ids as materialized", 1
    )[0]
    assert "current_family_nodes as materialized" in family_sql
    assert "from nebula_graph.base_nodes b" in family_projection
    assert family_projection.count("join nebula_graph.read_nodes current") == 1
    assert "order by element_id" in family_sql
    assert "order by b.element_id" not in family_sql
    assert "nebula_graph.base_nodes" not in recursive_expansion
    assert "nebula_graph.read_nodes" not in recursive_expansion
    assert "lateral" not in recursive_expansion
    assert "neighbor.node_id = current.supersedes_id" in recursive_expansion
    assert "neighbor.supersedes_id = current.node_id" in recursive_expansion

    candidate_ids_sql = edge_sql.split("candidate_edge_ids as", 1)[1].split(") select", 1)[0]
    assert candidate_ids_sql.count("join nebula_graph.read_relationships edge") == 2
    assert candidate_ids_sql.count("union") == 1
    assert "source.record as source_record" not in candidate_ids_sql
    assert "target.record as target_record" not in candidate_ids_sql
    assert edge_sql.count("join nebula_graph.read_nodes source") == 1
    assert edge_sql.count("join nebula_graph.read_nodes target") == 1
    assert edge_sql.count("edge.record->>'type' = any(%(edge_types)s::text[])") == 3
    assert edge_sql.index("where source.record->'properties'->>'owner_id'") < edge_sql.index(
        "order by edge.element_id"
    )
    assert edge_sql.index("order by edge.element_id") < edge_sql.rindex("limit %(row_limit)s")


def test_family_hydration_deduplicates_seed_ids_before_recursive_expansion() -> None:
    node = _nodes()[0]
    tx = _SyntheticTransaction((node,), (), node.id)
    candidate = tx.candidate_rows[0]
    view = tx.port._fetcher.fetch(node.id, owner_id=OWNER)

    tx.port._hydrate_snapshot(((candidate, view), (candidate, view)), OWNER)

    family_calls = [params for sql, params in tx.calls if sql == _READ_NODE_FAMILIES]
    assert family_calls
    assert all(params["node_ids"] == list(dict.fromkeys(params["node_ids"])) for params in family_calls)
    assert all(params["row_limit"] == _MAX_FAMILY_ROWS + 1 for params in family_calls)


def test_family_query_skips_known_nonfamily_nodes_but_keeps_unchecked_ids() -> None:
    source = Source(owner_id=OWNER, id="known-source", title="Synthetic source")
    rows = {source.id: _stored_node(source)}
    calls: list[tuple[str, dict]] = []

    def fetch(sql, params):
        parameters = dict(params)
        calls.append((sql, parameters))
        if sql == _READ_NODE_ROWS:
            return [rows[node_id] for node_id in parameters["node_ids"] if node_id in rows]
        if sql == _READ_NODE_FAMILIES:
            return []
        if sql == _READ_NEIGHBORHOOD_EDGES:
            return []
        raise AssertionError(f"unexpected synthetic SQL: {sql[:80]}")

    port = PostgresGraphSearchPort(fetch, owner_id=OWNER)
    port._hydrate_snapshot(((dict(node_id=source.id), None),), OWNER)
    assert not any(sql == _READ_NODE_FAMILIES for sql, _params in calls)

    calls.clear()
    port._hydrate_snapshot(((dict(node_id="not-yet-loaded"), None),), OWNER)
    family_calls = [params for sql, params in calls if sql == _READ_NODE_FAMILIES]
    assert len(family_calls) == 1
    assert family_calls[0]["node_ids"] == ["not-yet-loaded"]


def _family_records(size: int, *, cycle: bool = False):
    records = []
    for index in range(size):
        supersedes_id = None
        if cycle and size > 1:
            supersedes_id = f"family-{(index + 1) % size}"
        elif index:
            supersedes_id = f"family-{index - 1}"
        node = Idea(
            owner_id=OWNER,
            id=f"family-{index}",
            title=f"Family revision {index}",
            revision=index,
            supersedes_id=supersedes_id,
            egress_policy=EgressPolicy.SHAREABLE,
        )
        records.append(_record_from_row(_stored_node(node)))
    return tuple(records)


def test_unique_family_nodes_still_enforce_depth_from_each_seed() -> None:
    records = _family_records(_MAX_FAMILY_DEPTH + 1)

    with pytest.raises(GraphReadUnavailableError):
        _validate_revision_family_depth(
            records,
            [records[0].id, records[-1].id],
            OWNER,
        )


def test_wide_independent_revision_families_do_not_share_depth() -> None:
    records = tuple(
        _record_from_row(_stored_node(Idea(
            owner_id=OWNER,
            id=f"independent-{index}",
            title=f"Independent idea {index}",
            egress_policy=EgressPolicy.SHAREABLE,
        )))
        for index in range(_MAX_FAMILY_DEPTH + 1)
    )

    _validate_revision_family_depth(records, [record.id for record in records], OWNER)


def test_cyclic_revision_family_fails_closed_after_unique_expansion() -> None:
    records = _family_records(3, cycle=True)

    with pytest.raises(GraphReadNotFoundError):
        _validate_revision_family_depth(records, [records[0].id], OWNER)
