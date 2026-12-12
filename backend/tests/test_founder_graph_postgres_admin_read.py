from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json

import pytest

from nebula.founder_graph import (
    Asset,
    Claim,
    EgressPolicy,
    NodeType,
    RelationAssertion,
    RelationType,
    Source,
    Status,
    relation_assertion_structural_edges,
)
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_admin_read import (
    PostgresGraphAdminReadPort,
    _EDGE_PAGE,
    _NODE_PAGE,
)
from nebula.founder_graph_read import GraphReadNotFoundError
from nebula.graph_admin_mcp import GraphAdminSurface
from nebula.founder_graph_mcp import McpReadError


OWNER = "admin-read-owner"
OTHER = "another-owner"


def _stored_node(node):
    label = "RelationAssertion" if node.node_type is NodeType.RELATION_ASSERTION else "".join(
        part.capitalize() for part in node.node_type.value.split("_")
    )
    element_id = f"node:{node.id}"
    return {
        "element_id": element_id,
        "record": {
            "element_id": element_id,
            "record_type": "node",
            "labels": [label],
            "properties": node_properties(node),
        },
    }


def _stored_internal_lock(element_id, label, properties):
    return {
        "element_id": element_id,
        "record": {
            "element_id": element_id,
            "record_type": "node",
            "labels": [label],
            "properties": properties,
        },
    }


def _edge(source, relation, target, *, owner=None, status=None):
    source_element = f"node:{source}"
    target_element = f"node:{target}"
    element_id = f"edge:{source}:{relation}:{target}:{owner or 'legacy'}"
    properties = {}
    if owner is not ...:
        if owner is not None:
            properties["owner_id"] = owner
    if status is not None:
        properties.update({"status": status, "evidence_ids_json": "[]", "expires_at": None})
    return {
        "edge_element_id": element_id,
        "source_element_id": source_element,
        "target_element_id": target_element,
        "edge_record": {
            "element_id": element_id,
            "record_type": "relationship",
            "type": relation,
            "start_node_element_id": source_element,
            "end_node_element_id": target_element,
            "properties": properties,
        },
    }


class SyntheticAdminDb:
    def __init__(self, nodes=(), edges=()):
        self.nodes = deepcopy(list(nodes))
        self.edges = deepcopy(list(edges))
        self.calls = []

    def fetch(self, sql, params):
        params = dict(params)
        self.calls.append((sql, params))
        if sql == _NODE_PAGE:
            rows = [
                row for row in self.nodes
                if row["record"]["properties"].get("owner_id") == params["owner_id"]
                and row["element_id"] > params["after"]
            ]
            rows.sort(key=lambda row: row["element_id"])
            return rows[:params["limit"]]
        if sql == _EDGE_PAGE:
            by_element = {row["element_id"]: row for row in self.nodes}
            rows = []
            for edge in self.edges:
                record = edge["edge_record"]
                properties = record["properties"]
                if properties.get("owner_id") not in (None, params["owner_id"]):
                    continue
                if edge["edge_element_id"] <= params["after"]:
                    continue
                source = by_element.get(edge["source_element_id"])
                target = by_element.get(edge["target_element_id"])
                if source is None or target is None:
                    continue
                if (
                    source["record"]["properties"].get("owner_id") != params["owner_id"]
                    or target["record"]["properties"].get("owner_id") != params["owner_id"]
                ):
                    continue
                rows.append({
                    **deepcopy(edge),
                    "source_record": deepcopy(source["record"]),
                    "target_record": deepcopy(target["record"]),
                })
            rows.sort(key=lambda row: row["edge_element_id"])
            return rows[:params["limit"]]
        raise AssertionError(f"unexpected admin SQL: {sql}")


class AdminComposition:
    def __init__(self, reader):
        self.owner_id = OWNER
        self.reader = reader

    def read_admin_inventory(self):
        return self.reader.inventory()

    def read_admin_legacy_relations(self):
        return self.reader.legacy_relations()


def _relation_fixture():
    source = Claim(owner_id=OWNER, id="claim-source", text="Private source claim", confidence=0.8,
                   egress_policy=EgressPolicy.SHAREABLE)
    target = Claim(owner_id=OWNER, id="claim-target", text="Private target claim", confidence=0.8,
                   egress_policy=EgressPolicy.SHAREABLE)
    assertion = RelationAssertion(
        owner_id=OWNER, id="assertion-current", source_id=source.id, target_id=target.id,
        source_kind=NodeType.CLAIM, target_kind=NodeType.CLAIM,
        predicate=RelationType.DERIVED_FROM, assertion_family_id="assertion-family",
        status="proposed", confidence=0.8, egress_policy=EgressPolicy.SHAREABLE,
    )
    records = [_stored_node(node) for node in (source, target, assertion)]
    edges = [
        _edge(start, relation, end, owner=None)
        for start, relation, end in relation_assertion_structural_edges(assertion)
    ]
    edges.append(_edge(source.id, "REUSES", target.id, owner=None, status="confirmed"))
    edges.append(_edge(source.id, "FOREIGN_SEMANTIC", target.id, owner=OTHER, status="confirmed"))
    return records, edges, source, target, assertion


def test_inventory_uses_all_owner_keyset_pages_without_a_visual_node_limit():
    nodes = [
        _stored_node(Claim(owner_id=OWNER, id=f"claim-{index:04}", text="synthetic", confidence=0.5))
        for index in range(1005)
    ]
    db = SyntheticAdminDb(nodes)
    reader = PostgresGraphAdminReadPort(db.fetch, owner_id=OWNER)

    payloads, edges = reader.inventory()

    assert len(payloads) == 1005
    assert edges == ()
    pages = [params for sql, params in db.calls if sql == _NODE_PAGE]
    assert len(pages) == 3
    assert all(page["owner_id"] == OWNER and page["limit"] == 1000 for page in pages)
    assert pages[1]["after"] == "node:claim-0999"
    assert pages[2]["after"] == "node:claim-1004"


def test_inventory_skips_only_well_formed_owner_internal_locks_without_node_ids():
    node = Claim(owner_id=OWNER, id="visible-claim", text="synthetic", confidence=0.5)
    records = [
        _stored_internal_lock(
            "lock:assertion-family:synthetic",
            "FounderGraphAssertionFamilyLock",
            {"owner_id": OWNER, "family_key": "synthetic-family"},
        ),
        _stored_internal_lock(
            "lock:job-queue:synthetic",
            "FounderGraphJobQueueLock",
            {"owner_id": OWNER, "version": 0},
        ),
        _stored_node(node),
    ]
    reader = PostgresGraphAdminReadPort(SyntheticAdminDb(records).fetch, owner_id=OWNER)

    payloads, edges = reader.inventory()

    assert set(payloads) == {node.id}
    assert edges == ()


@pytest.mark.parametrize(
    "label,properties",
    [
        ("Claim", {"owner_id": OWNER, "node_type": NodeType.CLAIM.value}),
        ("UnknownInternalLock", {"owner_id": OWNER}),
        ("FounderGraphAssertionFamilyLock", {"owner_id": OWNER}),
        ("FounderGraphJobQueueLock", {"owner_id": OWNER, "version": True}),
    ],
)
def test_inventory_rejects_typed_unknown_and_malformed_locks_without_ids(label, properties):
    row = _stored_internal_lock(f"invalid:{label}", label, properties)
    reader = PostgresGraphAdminReadPort(SyntheticAdminDb([row]).fetch, owner_id=OWNER)

    with pytest.raises(GraphReadNotFoundError):
        reader.inventory()


def test_relation_assertion_uses_canonical_current_shareable_validation_and_legacy_edges():
    nodes, edges, _source, _target, assertion = _relation_fixture()
    db = SyntheticAdminDb(nodes, edges)
    reader = PostgresGraphAdminReadPort(db.fetch, owner_id=OWNER)

    step = reader.fetch_relation_assertion(assertion.id, owner_id=OWNER)
    payloads, structural = reader.inventory()
    legacy = reader.legacy_relations()

    assert (step.source_id, step.predicate, step.target_id) == (
        assertion.source_id, assertion.predicate.value, assertion.target_id,
    )
    assert len(payloads) == 3
    assert set(structural) == set(relation_assertion_structural_edges(assertion)) | {
        (assertion.source_id, "REUSES", assertion.target_id),
    }
    assert [item["relation"] for item in legacy] == ["REUSES"]
    assert not any(item["relation"] == "FOREIGN_SEMANTIC" for item in legacy)


def test_explicit_foreign_assertion_edge_is_not_used_and_invalidation_refreshes_snapshot():
    nodes, edges, _source, target, assertion = _relation_fixture()
    edges = [
        edge for edge in edges
        if edge["edge_record"]["type"] != "ASSERTS_TO"
    ]
    edges.append(_edge(assertion.id, "ASSERTS_TO", target.id, owner=OTHER))
    db = SyntheticAdminDb(nodes, edges)
    reader = PostgresGraphAdminReadPort(db.fetch, owner_id=OWNER)
    with pytest.raises(GraphReadNotFoundError):
        reader.fetch_relation_assertion(assertion.id, owner_id=OWNER)

    nodes, edges, _source, target, assertion = _relation_fixture()
    db = SyntheticAdminDb(nodes, edges)
    reader = PostgresGraphAdminReadPort(db.fetch, owner_id=OWNER)
    reader.fetch_relation_assertion(assertion.id, owner_id=OWNER)
    target_record = next(row for row in db.nodes if row["record"]["properties"].get("id") == target.id)
    properties = target_record["record"]["properties"]
    node_payload = json.loads(properties["payload_json"])
    properties["egress_policy"] = EgressPolicy.LOCAL_ONLY.value
    node_payload["egress_policy"] = EgressPolicy.LOCAL_ONLY.value
    properties["payload_json"] = json.dumps(node_payload, sort_keys=True, separators=(",", ":"))
    reader.invalidate()
    with pytest.raises(GraphReadNotFoundError):
        reader.fetch_relation_assertion(assertion.id, owner_id=OWNER)


def test_private_inventory_data_and_invalid_identity_never_escape_admin_output():
    private = Claim(owner_id=OWNER, id="private-claim-id", text="private claim body", confidence=0.8)
    db = SyntheticAdminDb([_stored_node(private)])
    reader = PostgresGraphAdminReadPort(db.fetch, owner_id=OWNER)
    result = GraphAdminSurface(AdminComposition(reader), reader).call("audit_graph", {}, owner_id=OWNER)
    serialized = json.dumps(result, ensure_ascii=False)
    assert "private-claim-id" not in serialized
    assert "private claim body" not in serialized
    assert result["summary"]["node_count"] == 0

    invalid = _stored_node(private)
    invalid["record"]["properties"]["node_type"] = "unsupported_kind"
    bad_reader = PostgresGraphAdminReadPort(SyntheticAdminDb([invalid]).fetch, owner_id=OWNER)
    with pytest.raises(McpReadError) as error:
        GraphAdminSurface(AdminComposition(bad_reader), bad_reader).call("audit_graph", {}, owner_id=OWNER)
    assert "private-claim-id" not in str(error.value)


def _hidden_with_embedding(node):
    row = _stored_node(node)
    properties = row["record"]["properties"]
    properties.update({
        "search_embedding": [0.1, 0.2],
        "embedding_content_hash": sha256(properties["search_text"].encode("utf-8")).hexdigest(),
        "embedding_dimensions": 2,
        "embedding_model_id": "synthetic-model",
        "embedding_model_revision": "synthetic-revision",
    })
    return row


def test_hidden_source_asset_and_claim_validate_original_embedding_then_decode_status():
    nodes = (
        Source(owner_id=OWNER, id="archived-source", title="Synthetic archived source",
               egress_policy=EgressPolicy.SHAREABLE, status=Status.ARCHIVED, revision=1),
        Asset(owner_id=OWNER, id="archived-asset", name="Synthetic archived asset",
              egress_policy=EgressPolicy.SHAREABLE, status=Status.ARCHIVED, revision=1),
        Claim(owner_id=OWNER, id="superseded-claim", text="Synthetic superseded claim", confidence=0.7,
              egress_policy=EgressPolicy.SHAREABLE, status=Status.SUPERSEDED, revision=1),
    )
    db = SyntheticAdminDb([_hidden_with_embedding(node) for node in nodes])
    reader = PostgresGraphAdminReadPort(db.fetch, owner_id=OWNER)

    payloads, _edges = reader.inventory()

    assert {payloads[node.id]["status"] for node in nodes} == {
        Status.ARCHIVED.value, Status.SUPERSEDED.value,
    }
    assert all(payloads[node.id]["revision"] == 1 for node in nodes)

    stale = _hidden_with_embedding(nodes[0])
    stale["record"]["properties"]["embedding_content_hash"] = "0" * 64
    bad_reader = PostgresGraphAdminReadPort(SyntheticAdminDb([stale]).fetch, owner_id=OWNER)
    with pytest.raises(GraphReadNotFoundError):
        bad_reader.inventory()
