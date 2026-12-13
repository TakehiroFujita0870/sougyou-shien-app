from __future__ import annotations

from collections.abc import Mapping
from hashlib import sha256

import pytest

from nebula.founder_graph import Asset, EgressPolicy, Idea, NodeType, Source
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_read import GraphReadSnapshot
from nebula.founder_graph_postgres_index import (
    GraphIndexInvalidRequest,
    GraphIndexUnavailable,
    _INDEX_NODE_IDENTITY,
    IndexDocument,
    IndexLease,
    PostgresGraphIndexPort,
    _BACKFILL_PAGE,
    _CLAIM_QUEUE,
    _EXISTING_DOCUMENT,
    _LEASED_ITEM,
    _LOCK_SOURCE_GENERATION,
    _SOURCE_GENERATION,
    _UPSERT_DOCUMENT,
)
from nebula.founder_graph_postgres_mcp_read import _FETCH_FAMILY
from nebula.founder_graph_postgres_search import (
    _READ_ASSERTION_FAMILIES,
    _READ_NEIGHBORHOOD_EDGES,
    _READ_NODE_FAMILIES,
    _READ_NODE_ROWS,
    _EMBEDDING_MODEL,
    public_search_hash,
    public_search_text,
)


OWNER = "owner-index-fixture"


def _node_row(node: Idea | Asset, element_id: str | None = None) -> dict:
    identity = element_id or f"runtime:{node.id}"
    properties = node_properties(node)
    record = {
        "element_id": identity,
        "record_type": "node",
        "labels": [{
            NodeType.IDEA.value: "Idea",
            NodeType.ASSET.value: "Asset",
            NodeType.PERSON.value: "Person",
        }.get(properties["node_type"], "Synthetic")],
        "properties": properties,
    }
    return {"element_id": identity, "record": record}


def _family_row(node: Idea | Asset, element_id: str, *, depth: int = 0) -> dict:
    properties = node_properties(node)
    return {
        "element_id": element_id,
        "labels": [{
            NodeType.IDEA.value: "Idea",
            NodeType.ASSET.value: "Asset",
            NodeType.PERSON.value: "Person",
        }.get(properties["node_type"], "Synthetic")],
        "id": properties["id"],
        "owner_id": properties["owner_id"],
        "node_type": properties["node_type"],
        "status": properties["status"],
        "revision": properties.get("revision", 0),
        "supersedes_id": properties.get("supersedes_id"),
        "egress_policy": properties["egress_policy"],
        "payload_json": properties["payload_json"],
        "depth": depth,
    }


class GraphFixture:
    def __init__(self, nodes: tuple[Idea | Asset, ...]):
        self.nodes = {node.id: node for node in nodes}
        self.rows = {node.id: _node_row(node) for node in nodes}
        self.indexed: dict[str, dict] = {}
        self.calls: list[tuple[str, dict]] = []

    def fetch(self, sql: str, params: Mapping[str, object]):
        values = dict(params)
        self.calls.append((sql, values))
        if sql == _FETCH_FAMILY:
            target = self.nodes.get(values["node_id"])
            if target is None or target.owner_id != values["owner_id"]:
                return []
            family = {target.id: target}
            changed = True
            while changed:
                changed = False
                for candidate in self.nodes.values():
                    if candidate.owner_id != target.owner_id or candidate.node_type != target.node_type:
                        continue
                    if candidate.id in family:
                        continue
                    if any(
                        candidate.supersedes_id == member.id or member.supersedes_id == candidate.id
                        for member in family.values()
                    ):
                        family[candidate.id] = candidate
                        changed = True
            return [_family_row(item, self.rows[item.id]["element_id"])
                    for item in family.values()]
        if sql == _READ_NODE_ROWS:
            return [self.rows[node_id] for node_id in values["node_ids"] if node_id in self.rows]
        if sql == _INDEX_NODE_IDENTITY:
            row = self.rows.get(values["node_id"])
            if row is None:
                return []
            properties = row["record"]["properties"]
            if properties["owner_id"] != values["owner_id"]:
                return []
            return [{
                "element_id": row["element_id"],
                "node_id": properties["id"],
                "owner_id": properties["owner_id"],
                "node_type": properties["node_type"],
            }]
        if sql == _READ_NODE_FAMILIES:
            return [{**row, "depth": 0} for row in self.rows.values()]
        if sql in {_READ_NEIGHBORHOOD_EDGES, _READ_ASSERTION_FAMILIES}:
            return []
        if sql == _BACKFILL_PAGE:
            return [{"node_id": node.id} for node in sorted(self.nodes.values(), key=lambda item: item.id)
                    if node.id > (values["after_node_id"] or "")][:values["row_limit"]]
        if sql == _EXISTING_DOCUMENT:
            return [self.indexed[values["node_id"]]] if values["node_id"] in self.indexed else []
        raise AssertionError(f"unexpected index query: {sql[:80]}")


class FakeCursor:
    def __init__(self, replies=()):
        self.replies = list(replies)
        self.calls: list[tuple[str, object]] = []

    def execute(self, sql, params=None):
        self.calls.append((sql, params))

    def fetchall(self):
        return self.replies.pop(0) if self.replies else []


def _port(nodes=(), cursor=None):
    graph = GraphFixture(tuple(nodes))
    db_cursor = cursor or FakeCursor()
    return graph, db_cursor, PostgresGraphIndexPort(db_cursor, graph.fetch, owner_id=OWNER)


def _revision_node(
    node_type: str,
    node_id: str,
    *,
    revision: int | None = None,
    supersedes_id: str | None = None,
    egress_policy: EgressPolicy = EgressPolicy.SHAREABLE,
) -> Idea | Asset:
    if node_type == NodeType.IDEA.value:
        return Idea(
            owner_id=OWNER,
            id=node_id,
            title=f"Title {node_id}",
            summary=f"Summary {node_id}",
            description=f"Description {node_id}",
            source_text=f"Private source {node_id}",
            revision=0 if revision is None else revision,
            supersedes_id=supersedes_id,
            egress_policy=egress_policy,
        )
    if node_type == NodeType.ASSET.value:
        return Asset(
            owner_id=OWNER,
            id=node_id,
            name=f"Name {node_id}",
            description=f"Description {node_id}",
            revision=1 if revision is None else revision,
            supersedes_id=supersedes_id,
            egress_policy=egress_policy,
        )
    raise AssertionError(f"unexpected node type: {node_type}")


def _assert_no_neighborhood_reads(graph: GraphFixture) -> None:
    assert not any(
        sql in {_READ_NODE_FAMILIES, _READ_NEIGHBORHOOD_EDGES, _READ_ASSERTION_FAMILIES}
        for sql, _params in graph.calls
    )


def test_preparation_reuses_current_shareable_mcp_projection_and_hash():
    idea = Idea(
        owner_id=OWNER,
        id="idea-current",
        title="Current founder idea",
        summary="Shareable summary",
        description="Current public description",
        source_text="private source must not be indexed",
        egress_policy=EgressPolicy.SHAREABLE,
    )
    graph, _cursor, port = _port((idea,))

    prepared = port.prepare_index_document(idea.id)

    assert prepared.document is not None
    assert prepared.document.element_id == f"runtime:{idea.id}"
    assert prepared.document.search_text == public_search_text(port._search._fetcher.fetch(idea.id, owner_id=OWNER))
    assert prepared.document.document_hash == public_search_hash(port._search._fetcher.fetch(idea.id, owner_id=OWNER))
    assert "private source" not in prepared.document.search_text
    assert all(params.get("owner_id") == OWNER for _sql, params in graph.calls if "owner_id" in params)


@pytest.mark.parametrize("node_type", [NodeType.IDEA.value, NodeType.ASSET.value])
def test_idea_and_asset_preparation_uses_current_mcp_fetch_without_graph_walk(node_type):
    current = _revision_node(node_type, f"{node_type}-current")
    unrelated = _revision_node(node_type, f"{node_type}-unrelated", egress_policy=EgressPolicy.LOCAL_ONLY)
    graph, _cursor, port = _port((current, unrelated))

    def unexpected_hydration(*_args, **_kwargs):
        raise AssertionError("single-record index preparation hydrated graph context")

    port._search._hydrate_snapshot = unexpected_hydration

    prepared = port.prepare_index_document(current.id)
    fetched = port._search._fetcher.fetch(current.id, owner_id=OWNER)

    assert prepared.document is not None
    assert prepared.document.node_type == node_type
    assert prepared.document.search_text == public_search_text(fetched)
    assert prepared.document.document_hash == public_search_hash(fetched)
    assert all(params.get("owner_id") == OWNER for _sql, params in graph.calls if "owner_id" in params)
    assert any(sql == _INDEX_NODE_IDENTITY for sql, _params in graph.calls)
    assert not any(sql == _READ_NODE_ROWS for sql, _params in graph.calls)
    _assert_no_neighborhood_reads(graph)


@pytest.mark.parametrize("node_type", [NodeType.IDEA.value, NodeType.ASSET.value])
def test_private_and_superseded_idea_or_asset_never_produce_index_documents(node_type):
    private = _revision_node(
        node_type, f"{node_type}-private", egress_policy=EgressPolicy.LOCAL_ONLY,
    )
    old_revision = 0 if node_type == NodeType.IDEA.value else 1
    old = _revision_node(node_type, f"{node_type}-old", revision=old_revision)
    current = _revision_node(
        node_type,
        f"{node_type}-new",
        revision=old_revision + 1,
        supersedes_id=old.id,
    )
    graph, _cursor, port = _port((private, old, current))

    assert port.prepare_index_document(private.id).document is None
    assert port.prepare_index_document(old.id).document is None
    assert port.prepare_index_document(current.id).document is not None
    _assert_no_neighborhood_reads(graph)


@pytest.mark.parametrize("node_type", [NodeType.IDEA.value, NodeType.ASSET.value])
def test_branched_idea_or_asset_revision_family_never_produces_documents(node_type):
    root_revision = 0 if node_type == NodeType.IDEA.value else 1
    root = _revision_node(node_type, f"{node_type}-root", revision=root_revision)
    branch_revision = root_revision + 1
    first_branch = _revision_node(
        node_type, f"{node_type}-branch-a", revision=branch_revision, supersedes_id=root.id,
    )
    second_branch = _revision_node(
        node_type, f"{node_type}-branch-b", revision=branch_revision, supersedes_id=root.id,
    )
    graph, _cursor, port = _port((root, first_branch, second_branch))

    assert port.prepare_index_document(root.id).document is None
    assert port.prepare_index_document(first_branch.id).document is None
    assert port.prepare_index_document(second_branch.id).document is None
    _assert_no_neighborhood_reads(graph)


def test_private_and_superseded_revisions_never_produce_documents():
    private = Idea(
        owner_id=OWNER, id="idea-private", title="private founder notes",
        egress_policy=EgressPolicy.LOCAL_ONLY,
    )
    old = Idea(owner_id=OWNER, id="idea-old", title="old shareable revision", revision=1,
               egress_policy=EgressPolicy.SHAREABLE)
    current = Idea(owner_id=OWNER, id="idea-new", title="current shareable revision", revision=2,
                   supersedes_id=old.id, egress_policy=EgressPolicy.SHAREABLE)

    _graph, _cursor, port = _port((private,))
    assert port.prepare_index_document(private.id).document is None
    _graph, _cursor, port = _port((old, current))
    assert port.prepare_index_document(old.id).document is None
    assert port.prepare_index_document(current.id).document is not None


def test_unchanged_index_entry_is_detected_without_new_embedding_work():
    idea = Idea(owner_id=OWNER, id="idea-unchanged", title="same projection",
                egress_policy=EgressPolicy.SHAREABLE)
    graph, _cursor, port = _port((idea,))
    view = port._search._fetcher.fetch(idea.id, owner_id=OWNER)
    graph.indexed[idea.id] = {
        "owner_id": OWNER,
        "element_id": f"runtime:{idea.id}",
        "node_id": idea.id,
        "node_type": "idea",
        "search_text": public_search_text(view),
        "document_hash": public_search_hash(view),
        "egress_policy": "shareable",
        "is_current": True,
        "deleted": False,
        "model_id": _EMBEDDING_MODEL,
    }

    prepared = port.prepare_index_document(idea.id)

    assert prepared.document is not None
    assert prepared.unchanged is True


def test_invalid_or_missing_document_inputs_fail_closed_without_text_fallback():
    idea = Idea(owner_id=OWNER, id="idea-oversized", title="x" * 16_001,
                egress_policy=EgressPolicy.SHAREABLE)
    _graph, _cursor, port = _port((idea,))
    assert port.prepare_index_document(idea.id).document is None
    with pytest.raises(GraphIndexInvalidRequest):
        port.prepare_index_document("x" * 201)


def test_clearly_private_record_exits_before_snapshot_hydration():
    private = Idea(
        owner_id=OWNER, id="idea-private-fast-path", title="private title",
        egress_policy=EgressPolicy.LOCAL_ONLY,
    )
    graph, _cursor, port = _port((private,))

    assert port.prepare_index_document(private.id).document is None
    assert not any(sql == _READ_NODE_ROWS for sql, _params in graph.calls)
    _assert_no_neighborhood_reads(graph)


def test_source_indexing_still_requires_canonical_snapshot_eligibility():
    source = Source(
        owner_id=OWNER, id="source-current", title="Current source",
        egress_policy=EgressPolicy.SHAREABLE,
    )
    graph, _cursor, port = _port((source,))
    snapshot = GraphReadSnapshot((source,), (), (), (), ())
    hydration_calls = []

    def reject_from_canonical_snapshot(candidates, owner_id):
        hydration_calls.append((candidates, owner_id))
        view = port._search._fetcher.fetch(source.id, owner_id=owner_id)
        return snapshot, {source.id: view}, set()

    port._search._hydrate_snapshot = reject_from_canonical_snapshot

    prepared = port.prepare_index_document(source.id)

    assert prepared.document is None
    assert hydration_calls and hydration_calls[0][1] == OWNER
    assert any(sql == _INDEX_NODE_IDENTITY for sql, _params in graph.calls)


def test_index_snapshot_reuses_exact_node_rows_within_repeatable_read_preparation():
    idea = Idea(owner_id=OWNER, id="idea-row-cache", title="Cache fixture")
    graph, _cursor, port = _port((idea,))
    params = {"owner_id": OWNER, "node_ids": [idea.id], "row_limit": 1001}

    first = port._search_fetch_rows(_READ_NODE_ROWS, params)
    second = port._search_fetch_rows(_READ_NODE_ROWS, params)

    assert first == second
    assert sum(sql == _READ_NODE_ROWS for sql, _params in graph.calls) == 1


def test_claim_is_owner_locked_bounded_and_uses_fencing_token():
    cursor = FakeCursor([[], [("read committed",)], [(7,)], [(OWNER, "idea-one", "a" * 32, 1)]])
    graph = GraphFixture(())
    port = PostgresGraphIndexPort(cursor, graph.fetch, owner_id=OWNER)

    leases = port.claim_ready(lease_token="a" * 32, limit=20)

    assert leases == (IndexLease(OWNER, "idea-one", "a" * 32, 1, 7),)
    assert cursor.calls[0][0].startswith("SELECT pg_advisory_xact_lock")
    assert cursor.calls[2][0] == _SOURCE_GENERATION
    claim_sql = next(sql for sql, _params in cursor.calls if sql == _CLAIM_QUEUE)
    assert "FOR UPDATE SKIP LOCKED" in claim_sql
    assert dict(cursor.calls[-1][1])["limit"] == 20
    assert dict(cursor.calls[-1][1])["node_id"] is None


def test_claim_specific_node_filters_before_limit_and_requires_single_item():
    cursor = FakeCursor([[], [("read committed",)], [(3,)], [(OWNER, "idea-target", "b" * 32, 1)]])
    port = PostgresGraphIndexPort(cursor, GraphFixture(()).fetch, owner_id=OWNER)

    leases = port.claim_ready(lease_token="b" * 32, limit=1, node_id="idea-target")

    assert leases == (IndexLease(OWNER, "idea-target", "b" * 32, 1, 3),)
    claim_sql, params = next((sql, params) for sql, params in cursor.calls if sql == _CLAIM_QUEUE)
    assert claim_sql.index("node_id=%(node_id)s") < claim_sql.index("LIMIT %(limit)s")
    assert dict(params)["node_id"] == "idea-target"

    with pytest.raises(GraphIndexInvalidRequest):
        port.claim_ready(lease_token="c" * 32, limit=2, node_id="idea-target")
    with pytest.raises(GraphIndexInvalidRequest):
        port.claim_ready(lease_token="c" * 32, limit=1, node_id=" idea-target ")


@pytest.mark.parametrize("generation_rows", [[], [(None,)], [("1",)], [(-1,)]])
def test_claim_rejects_missing_or_invalid_source_generation(generation_rows):
    cursor = FakeCursor([[], [("read committed",)], generation_rows])
    port = PostgresGraphIndexPort(cursor, GraphFixture(()).fetch, owner_id=OWNER)

    with pytest.raises(GraphIndexUnavailable):
        port.claim_ready(lease_token="c" * 32, limit=1)


def test_finish_requires_live_fence_and_upserts_within_the_owner_transaction():
    lease = IndexLease(OWNER, "idea-index", "b" * 32, 1, 9)
    document = IndexDocument(
        OWNER, "runtime:idea-index", "idea-index", "idea", "safe title",
        sha256(b"safe title").hexdigest(),
    )
    cursor = FakeCursor([
        [], [("read committed",)], [(OWNER, lease.node_id, lease.lease_token)],
        [(lease.source_generation,)], [(lease.node_id,)],
    ])
    graph = GraphFixture(())
    port = PostgresGraphIndexPort(cursor, graph.fetch, owner_id=OWNER)
    port.prepare_index_document = lambda _node_id: (_ for _ in ()).throw(
        AssertionError("stable generation must not hydrate under the owner lock")
    )
    port._existing_document_matches = lambda _expected: False
    vector = [0.125] * 1024

    outcome = port.finish_item(lease, expected=document, embedding=vector)

    assert outcome == "indexed"
    assert next(sql for sql, _params in cursor.calls if sql == _UPSERT_DOCUMENT)
    upsert_params = dict(next(params for sql, params in cursor.calls if sql == _UPSERT_DOCUMENT))
    assert upsert_params["search_text"] == "safe title"
    assert len(upsert_params["embedding"].strip("[]").split(",")) == 1024
    assert cursor.calls[0][0].startswith("SELECT pg_advisory_xact_lock")
    assert any(sql == _LOCK_SOURCE_GENERATION for sql, _ in cursor.calls)
    assert any(sql.strip().startswith("DELETE FROM nebula_graph.search_index_queue") for sql, _ in cursor.calls)


@pytest.mark.parametrize("attempts,expected_outcome", [(1, "requeued"), (5, "failed")])
def test_finish_requeues_changed_generation_before_any_index_upsert(attempts, expected_outcome):
    lease = IndexLease(OWNER, "idea-index", "d" * 32, attempts, 5)
    expected = IndexDocument(OWNER, "runtime:idea-index", "idea-index", "idea", "old text",
                             sha256(b"old text").hexdigest())
    cursor = FakeCursor([
        [], [("read committed",)], [(OWNER, lease.node_id, lease.lease_token)],
        [(lease.source_generation + 1,)], [(lease.node_id,)],
    ])
    graph = GraphFixture(())
    port = PostgresGraphIndexPort(cursor, graph.fetch, owner_id=OWNER)
    port.prepare_index_document = lambda _node_id: (_ for _ in ()).throw(
        AssertionError("source generation mismatch must not hydrate under the owner lock")
    )

    outcome = port.finish_item(lease, expected=expected, embedding=[0.25] * 1024)

    assert outcome == expected_outcome
    assert not any("INSERT INTO nebula_graph.search_documents" in sql for sql, _ in cursor.calls)
    assert any("source_changed" in sql for sql, _ in cursor.calls)
    assert any(sql == _LOCK_SOURCE_GENERATION for sql, _ in cursor.calls)


def test_finish_with_lost_lease_is_fenced_before_source_or_index_reads():
    lease = IndexLease(OWNER, "idea-index", "e" * 32, 1, 0)
    cursor = FakeCursor([[], [("read committed",)], []])
    graph = GraphFixture(())
    port = PostgresGraphIndexPort(cursor, graph.fetch, owner_id=OWNER)
    port.prepare_index_document = lambda _node_id: (_ for _ in ()).throw(AssertionError("fenced work was re-read"))

    outcome = port.finish_item(lease, expected=None, embedding=None)

    assert outcome == "fenced"
    assert not any("search_documents" in sql for sql, _ in cursor.calls)


def test_invalid_vectors_do_not_reach_postgres():
    lease = IndexLease(OWNER, "idea-index", "c" * 32, 1, 0)
    cursor = FakeCursor()
    graph = GraphFixture(())
    port = PostgresGraphIndexPort(cursor, graph.fetch, owner_id=OWNER)
    document = IndexDocument(OWNER, "element", "idea-index", "idea", "title", "0" * 64)
    with pytest.raises(GraphIndexInvalidRequest):
        port.finish_item(lease, expected=document, embedding=[float("nan")] * 1024)
    assert cursor.calls == []


def test_backfill_page_uses_bounded_keyset_and_returns_resume_cursor():
    graph = GraphFixture(tuple(
        Idea(owner_id=OWNER, id=f"idea-{index:02d}", title=f"Idea {index}", egress_policy=EgressPolicy.SHAREABLE)
        for index in range(3)
    ))
    cursor = FakeCursor([[], [("read committed",)]])
    port = PostgresGraphIndexPort(cursor, graph.fetch, owner_id=OWNER)

    page = port.backfill_page(limit=2)

    assert page.node_ids == ("idea-00", "idea-01")
    assert page.next_cursor == "idea-01"
    query = next(params for sql, params in graph.calls if sql == _BACKFILL_PAGE)
    assert query["row_limit"] == 3
    assert any(sql.strip().startswith("INSERT INTO nebula_graph.search_index_queue") for sql, _ in cursor.calls)
