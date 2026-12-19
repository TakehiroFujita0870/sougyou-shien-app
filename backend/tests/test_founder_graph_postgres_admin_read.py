from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json
import math

import pytest

from nebula.founder_graph import (
    Asset,
    Claim,
    Evidence,
    EgressPolicy,
    Facet,
    Idea,
    NodeType,
    RelationAssertion,
    RelationType,
    Source,
    Status,
    relation_assertion_structural_edges,
)
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_neo4j_idea_brief import _serialize_persisted_idea_brief
from nebula.founder_graph_postgres_admin_read import (
    PostgresGraphAdminReadPort,
    _EDGE_PAGE,
    _NODE_PAGE,
)
from nebula.founder_graph_postgres_mcp_read import _FETCH_FAMILY, _FETCH_MANY_TARGETS
from nebula.founder_graph_read import GraphReadError, GraphReadNotFoundError
from nebula.graph_admin_audit import safe_graph
from nebula.graph_admin_mcp import GraphAdminSurface
from nebula.founder_graph_mcp import McpReadError
from nebula.idea_brief import IdeaBriefSection, IdeaBriefVersion


OWNER = "admin-read-owner"
OTHER = "another-owner"


def _valid_vector(properties, vector_name, dimensions_name):
    if vector_name not in properties:
        return True
    vector = properties[vector_name]
    if type(vector) is not list:
        return False
    for item in vector:
        if type(item) not in (int, float):
            return False
        try:
            if not math.isfinite(item):
                return False
        except OverflowError:
            return False
    if not vector or dimensions_name not in properties:
        return True
    dimensions = properties[dimensions_name]
    return type(dimensions) is int and dimensions > 0 and len(vector) == dimensions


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


def _stored_brief(brief):
    properties = _serialize_persisted_idea_brief(brief)
    element_id = f"node:{brief.id}"
    return {
        "element_id": element_id,
        "record": {
            "element_id": element_id,
            "record_type": "node",
            "labels": ["IdeaBriefVersion"],
            "properties": properties,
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
            page = deepcopy(rows[:params["limit"]])
            for row in page:
                properties = row["record"]["properties"]
                labels = row["record"]["labels"]
                if (
                    properties.get("node_type") is None
                    and "IdeaBriefVersion" not in labels
                    and "FounderGraphAssertionFamilyLock" not in labels
                    and "FounderGraphJobQueueLock" not in labels
                ):
                    row["record"]["properties"] = {
                        key: properties[key] for key in ("owner_id", "id") if key in properties
                    }
                    properties = row["record"]["properties"]
                validated_hidden_statuses = {
                    "retracted", "superseded", "expired", "cancelled", "revoked", "archived",
                }
                validated_source_kinds = {"source", "source_revision", "content_chunk"}
                validation_path = (
                    properties.get("status") in validated_hidden_statuses
                    or properties.get("node_type") in validated_source_kinds
                )
                vectors_are_valid = (
                    _valid_vector(properties, "search_embedding", "embedding_dimensions")
                    and _valid_vector(
                        properties, "search_embedding_e5base", "embedding_e5base_dimensions",
                    )
                )
                if not validation_path or vectors_are_valid:
                    properties.pop("search_embedding", None)
                    properties.pop("search_embedding_e5base", None)
            return page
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
                    "source_id": source["record"]["properties"].get("id"),
                    "source_owner_id": source["record"]["properties"].get("owner_id"),
                    "target_id": target["record"]["properties"].get("id"),
                    "target_owner_id": target["record"]["properties"].get("owner_id"),
                })
            rows.sort(key=lambda row: row["edge_element_id"])
            return rows[:params["limit"]]
        if sql == _FETCH_MANY_TARGETS:
            rows = []
            requested = set(params["node_ids"])
            matching = [
                row for row in self.nodes
                if row["record"]["properties"].get("owner_id") == params["owner_id"]
                and row["record"]["properties"].get("id") in requested
            ]
            matching.sort(key=lambda row: (
                row["record"]["properties"].get("id", ""), row["element_id"],
            ))
            seen = {}
            for row in matching:
                record = row["record"]
                properties = record["properties"]
                identity = properties["id"]
                if seen.get(identity, 0) >= params["target_limit"]:
                    continue
                seen[identity] = seen.get(identity, 0) + 1
                rows.append({
                    "seed_id": identity,
                    "element_id": row["element_id"],
                    "labels": record["labels"],
                    "id": identity,
                    "owner_id": properties.get("owner_id"),
                    "node_type": properties.get("node_type"),
                    "status": properties.get("status"),
                    "revision": properties.get("revision"),
                    "supersedes_id": properties.get("supersedes_id"),
                    "egress_policy": properties.get("egress_policy"),
                    "payload_json": properties.get("payload_json"),
                    "depth": 0,
                })
            return rows
        if sql == _FETCH_FAMILY:
            matching = [
                row for row in self.nodes
                if row["record"]["properties"].get("owner_id") == params["owner_id"]
                and row["record"]["properties"].get("id") == params["node_id"]
            ]
            result = []
            for row in matching[:2]:
                record = row["record"]
                properties = record["properties"]
                result.append({
                    "element_id": row["element_id"], "labels": record["labels"],
                    "id": properties.get("id"), "owner_id": properties.get("owner_id"),
                    "node_type": properties.get("node_type"), "status": properties.get("status"),
                    "revision": properties.get("revision"),
                    "supersedes_id": properties.get("supersedes_id"),
                    "egress_policy": properties.get("egress_policy"),
                    "payload_json": properties.get("payload_json"), "depth": 0,
                })
            return result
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


def test_admin_inventory_compacts_kindless_management_envelopes_and_keeps_edge_identity():
    admin = _stored_internal_lock(
        "node:admin-audit", "FounderGraphAudit",
        {
            "owner_id": OWNER, "id": "admin-audit",
            "private_audit_body": "synthetic management payload" * 100,
        },
    )
    claim = _stored_node(Claim(
        owner_id=OWNER, id="shareable-claim", text="Synthetic claim", confidence=0.5,
        egress_policy=EgressPolicy.SHAREABLE,
    ))
    db = SyntheticAdminDb([admin, claim], [_edge("admin-audit", "HAS_AUDIT", claim["record"]["properties"]["id"])])
    projected = db.fetch(_NODE_PAGE, {"owner_id": OWNER, "after": "", "limit": 1000})
    compact_admin = next(row for row in projected if row["record"]["labels"] == ["FounderGraphAudit"])
    reader = PostgresGraphAdminReadPort(db.fetch, owner_id=OWNER)

    payloads, edges = reader.inventory()

    assert compact_admin["record"]["properties"] == {"owner_id": OWNER, "id": "admin-audit"}
    assert "admin-audit" not in payloads
    assert ("admin-audit", "HAS_AUDIT", "shareable-claim") in edges
    assert "private_audit_body" not in json.dumps(projected)


def test_audit_batches_canonical_reads_without_changing_page_or_summary_contract():
    count = 121
    nodes = [
        _stored_node(Claim(
            owner_id=OWNER, id=f"shareable-claim-{index:03}",
            text=f"synthetic body {index}", confidence=0.5,
            egress_policy=EgressPolicy.SHAREABLE,
        ))
        for index in range(count)
    ]
    db = SyntheticAdminDb(nodes)
    reader = PostgresGraphAdminReadPort(db.fetch, owner_id=OWNER)

    surface = GraphAdminSurface(AdminComposition(reader), reader)
    result = surface.call(
        "audit_graph", {"limit": 1}, owner_id=OWNER,
    )

    batch_queries = [sql for sql, _params in db.calls if sql == _FETCH_MANY_TARGETS]
    assert len(batch_queries) == 3
    assert all(len(params["node_ids"]) <= 50 for sql, params in db.calls if sql == _FETCH_MANY_TARGETS)
    assert not any(sql == _FETCH_FAMILY for sql, _params in db.calls)
    assert result["collection"] == "nodes"
    assert result["total"] == result["summary"]["node_count"] == count
    assert len(result["results"]) == 1
    assert "synthetic body" not in json.dumps(result, ensure_ascii=False)

    next_page = surface.call(
        "audit_graph", {"limit": 1, "cursor": result["next_cursor"]}, owner_id=OWNER,
    )
    assert next_page["snapshot_id"] == result["snapshot_id"]
    assert next_page["summary"] == result["summary"]
    assert next_page["total"] == result["total"]
    assert next_page["results"][0]["id"] != result["results"][0]["id"]
    assert len([sql for sql, _params in db.calls if sql == _FETCH_MANY_TARGETS]) == 6


def test_audit_reuses_snapshot_for_revision_family_reads():
    ideas = [
        Idea(
            owner_id=OWNER, id=f"shareable-idea-{index:03}", title=f"Synthetic idea {index}",
            egress_policy=EgressPolicy.SHAREABLE,
        )
        for index in range(61)
    ]
    db = SyntheticAdminDb([_stored_node(idea) for idea in ideas])
    reader = PostgresGraphAdminReadPort(db.fetch, owner_id=OWNER)

    graph, _payloads, _edges = safe_graph(AdminComposition(reader), reader)

    assert graph["summary"]["node_count"] == len(ideas)
    assert not any(sql in {_FETCH_FAMILY, _FETCH_MANY_TARGETS} for sql, _params in db.calls)


def test_snapshot_family_validation_rejects_active_public_predecessor_of_private_idea():
    predecessor = Idea(
        owner_id=OWNER, id="shareable-active-predecessor", title="Synthetic predecessor",
        status=Status.ACTIVE, egress_policy=EgressPolicy.SHAREABLE,
    )
    private_successor = Idea(
        owner_id=OWNER, id="private-active-successor", title="Synthetic private successor",
        status=Status.ACTIVE, egress_policy=EgressPolicy.LOCAL_ONLY,
        revision=predecessor.revision + 1, supersedes_id=predecessor.id,
    )
    db = SyntheticAdminDb([_stored_node(predecessor), _stored_node(private_successor)])
    reader = PostgresGraphAdminReadPort(db.fetch, owner_id=OWNER)

    graph, _payloads, _edges = safe_graph(AdminComposition(reader), reader)

    assert graph["summary"]["node_count"] == 0
    assert predecessor.id not in json.dumps(graph, ensure_ascii=False)
    assert not any(sql == _FETCH_FAMILY for sql, _params in db.calls)


def test_audit_resolves_shareable_briefs_from_the_inventory_snapshot():
    idea = Idea(
        owner_id=OWNER, id="shareable-idea", title="Synthetic idea",
        egress_policy=EgressPolicy.SHAREABLE,
    )
    brief = IdeaBriefVersion(
        owner_id=OWNER, id="shareable-brief", idea_lineage_root_id=idea.id,
        based_on_idea_id=idea.id, egress_policy="shareable",
    )
    db = SyntheticAdminDb([_stored_node(idea), _stored_brief(brief)])
    reader = PostgresGraphAdminReadPort(db.fetch, owner_id=OWNER)

    graph, _payloads, _edges = safe_graph(AdminComposition(reader), reader)

    assert {node["id"] for node in graph["collections"]["nodes"]} == {idea.id, brief.id}
    assert reader.fetch_idea_brief_ids([idea.id], owner_id=OWNER) == {idea.id: brief.id}
    assert not any("idea_brief" in sql.lower() for sql, _params in db.calls)


def test_audit_does_not_expose_a_brief_through_a_private_newer_idea():
    predecessor = Idea(
        owner_id=OWNER, id="shareable-idea-predecessor", title="Synthetic predecessor",
        egress_policy=EgressPolicy.SHAREABLE, status=Status.SUPERSEDED, revision=1,
    )
    private_successor = Idea(
        owner_id=OWNER, id="private-idea-successor", title="Private successor",
        egress_policy=EgressPolicy.LOCAL_ONLY, status=Status.ACTIVE, revision=2,
        supersedes_id=predecessor.id,
    )
    brief = IdeaBriefVersion(
        owner_id=OWNER, id="predecessor-brief", idea_lineage_root_id=predecessor.id,
        based_on_idea_id=predecessor.id, egress_policy="shareable",
    )
    reader = PostgresGraphAdminReadPort(
        SyntheticAdminDb([_stored_node(predecessor), _stored_node(private_successor), _stored_brief(brief)]).fetch,
        owner_id=OWNER,
    )

    graph, _payloads, _edges = safe_graph(AdminComposition(reader), reader)

    assert graph["summary"]["node_count"] == 0
    assert reader.fetch_idea_brief_ids([predecessor.id, private_successor.id], owner_id=OWNER) == {}


def test_audit_keeps_a_private_newer_revision_from_exposing_its_public_predecessor():
    predecessor = Asset(
        owner_id=OWNER, id="shareable-predecessor", name="synthetic predecessor",
        egress_policy=EgressPolicy.SHAREABLE, status=Status.SUPERSEDED, revision=1,
    )
    private_successor = Asset(
        owner_id=OWNER, id="private-successor", name="private synthetic successor",
        egress_policy=EgressPolicy.LOCAL_ONLY, status=Status.ACTIVE, revision=2,
        supersedes_id=predecessor.id,
    )
    reader = PostgresGraphAdminReadPort(
        SyntheticAdminDb([_stored_node(predecessor), _stored_node(private_successor)]).fetch,
        owner_id=OWNER,
    )

    result = GraphAdminSurface(AdminComposition(reader), reader).call(
        "audit_graph", {}, owner_id=OWNER,
    )

    serialized = json.dumps(result, ensure_ascii=False)
    assert result["summary"]["node_count"] == 0
    assert predecessor.id not in serialized
    assert private_successor.id not in serialized
    assert private_successor.name not in serialized


def _legacy_evidence_fixture():
    claim = Claim(owner_id=OWNER, id="legacy-evidence-claim", text="Synthetic claim", confidence=0.8)
    evidence = Evidence(
        owner_id=OWNER, id="legacy-evidence-node", claim_id=claim.id,
        material_id="legacy-material", excerpt="synthetic excerpt",
    )
    row = _stored_node(evidence)
    properties = row["record"]["properties"]
    raw_payload = json.loads(properties["payload_json"])
    raw_payload.pop("content_chunk_id")
    raw_payload.pop("char_start")
    raw_payload.pop("char_end")
    raw_payload["chunk_id"] = "legacy-chunk-reference"
    properties["payload_json"] = json.dumps(raw_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return [
        _stored_node(claim), row,
    ], [_edge(claim.id, "HAS_EVIDENCE", evidence.id, owner=None)], raw_payload, evidence


def test_exact_legacy_evidence_is_preserved_as_raw_inventory_only():
    nodes, edges, raw_payload, evidence = _legacy_evidence_fixture()
    reader = PostgresGraphAdminReadPort(SyntheticAdminDb(nodes, edges).fetch, owner_id=OWNER)

    payloads, structural_edges = reader.inventory()

    assert payloads[evidence.id] == {**raw_payload, "node_type": NodeType.EVIDENCE.value}
    assert ("legacy-evidence-claim", "HAS_EVIDENCE", evidence.id) in structural_edges
    snapshot = reader._snapshot_port.snapshot
    assert snapshot is not None
    assert snapshot.relations == ()
    assert not any(isinstance(node, Evidence) for node in snapshot.nodes)
    assert "content_chunk_id" not in payloads[evidence.id]
    assert "char_start" not in payloads[evidence.id]
    assert "char_end" not in payloads[evidence.id]
    with pytest.raises(GraphReadNotFoundError):
        reader.fetch(evidence.id, owner_id=OWNER)
    reader.invalidate()
    assert reader._raw_only_node_ids == set()
    reader.inventory()
    assert evidence.id in reader._raw_only_node_ids
    with pytest.raises(GraphReadNotFoundError):
        reader.fetch(evidence.id, owner_id=OWNER)


def test_raw_only_fetch_is_guarded_before_first_read_and_after_invalidation():
    nodes, edges, _raw_payload, evidence = _legacy_evidence_fixture()
    db = SyntheticAdminDb(nodes, edges)
    reader = PostgresGraphAdminReadPort(db.fetch, owner_id=OWNER)

    with pytest.raises(GraphReadNotFoundError):
        reader.fetch(evidence.id, owner_id=OWNER)
    assert reader._cache is not None
    assert evidence.id in reader._raw_only_node_ids
    assert all(sql != _FETCH_FAMILY for sql, _params in db.calls)

    reader.invalidate()
    calls_before = len(db.calls)
    with pytest.raises(GraphReadNotFoundError):
        reader.fetch(evidence.id, owner_id=OWNER)
    refreshed_calls = db.calls[calls_before:]
    assert any(sql == _NODE_PAGE for sql, _params in refreshed_calls)
    assert evidence.id in reader._raw_only_node_ids
    assert all(sql != _FETCH_FAMILY for sql, _params in refreshed_calls)

    reader.invalidate()
    with pytest.raises(GraphReadNotFoundError):
        reader.fetch(evidence.id, owner_id=OTHER)
    with pytest.raises(GraphReadError):
        reader.fetch("", owner_id=OWNER)
    assert reader._cache is None


@pytest.mark.parametrize("corruption", ["unknown_field", "blank_chunk_id", "non_string_chunk_id"])
def test_known_node_decode_failures_remain_raw_only(corruption):
    nodes, edges, _raw_payload, evidence = _legacy_evidence_fixture()
    payload_json = nodes[1]["record"]["properties"]["payload_json"]
    payload = json.loads(payload_json)
    if corruption == "unknown_field":
        payload["unrecognized_field"] = "unexpected"
    elif corruption == "blank_chunk_id":
        payload["chunk_id"] = "   "
    else:
        payload["chunk_id"] = 42
    nodes[1]["record"]["properties"]["payload_json"] = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    reader = PostgresGraphAdminReadPort(SyntheticAdminDb(nodes, edges).fetch, owner_id=OWNER)

    inventory, structural_edges = reader.inventory()

    assert inventory[evidence.id] == {**payload, "node_type": NodeType.EVIDENCE.value}
    assert ("legacy-evidence-claim", "HAS_EVIDENCE", evidence.id) in structural_edges
    assert not any(isinstance(node, Evidence) for node in reader._snapshot_port.snapshot.nodes)
    with pytest.raises(GraphReadNotFoundError):
        reader.fetch(evidence.id, owner_id=OWNER)


@pytest.mark.parametrize("field,value", [
    ("id", "different-id"),
    ("owner_id", OTHER),
    ("status", "superseded"),
    ("egress_policy", EgressPolicy.SHAREABLE.value),
])
def test_payload_common_identity_and_policy_mismatches_are_rejected(field, value):
    nodes, edges, _raw_payload, _evidence = _legacy_evidence_fixture()
    payload = json.loads(nodes[1]["record"]["properties"]["payload_json"])
    payload[field] = value
    nodes[1]["record"]["properties"]["payload_json"] = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    reader = PostgresGraphAdminReadPort(SyntheticAdminDb(nodes, edges).fetch, owner_id=OWNER)

    with pytest.raises(GraphReadNotFoundError):
        reader.inventory()


def test_invalid_relation_assertion_is_raw_only_and_audited_as_invalid():
    nodes, edges, _source, _target, assertion = _relation_fixture()
    assertion_row = next(row for row in nodes if row["record"]["properties"].get("id") == assertion.id)
    properties = assertion_row["record"]["properties"]
    payload = json.loads(properties["payload_json"])
    payload["predicate"] = "unsupported-predicate"
    properties["payload_json"] = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    reader = PostgresGraphAdminReadPort(SyntheticAdminDb(nodes, edges).fetch, owner_id=OWNER)

    inventory, structural_edges = reader.inventory()

    assert inventory[assertion.id]["predicate"] == "unsupported-predicate"
    assert set(structural_edges) == set(relation_assertion_structural_edges(assertion)) | {
        ("claim-source", "REUSES", "claim-target"),
    }
    snapshot = reader._snapshot_port.snapshot
    assert snapshot is not None
    assert not any(isinstance(node, RelationAssertion) for node in snapshot.nodes)
    with pytest.raises(GraphReadNotFoundError):
        reader.fetch(assertion.id, owner_id=OWNER)
    with pytest.raises(GraphReadNotFoundError):
        reader.fetch_relation_assertion(assertion.id, owner_id=OWNER)
    graph, _payloads, _edges = safe_graph(AdminComposition(reader), reader)
    assert any(
        item.get("id") == assertion.id and item.get("state") == "invalid_support_or_lineage"
        for item in graph["collections"]["invalid_relations"]
    )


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


@pytest.mark.parametrize("restriction", [None, "local", "foreign", "stale", "revoked", "unknown", "damaged", "archived"])
def test_brief_classification_survives_only_with_current_shared_support(restriction):
    idea = Idea(owner_id=OWNER, title="Synthetic idea", egress_policy=EgressPolicy.SHAREABLE)
    facet = Facet(
        owner_id=OTHER if restriction == "foreign" else OWNER, namespace="market", value="Synthetic term",
        egress_policy=EgressPolicy.LOCAL_ONLY if restriction == "local" else EgressPolicy.SHAREABLE,
        status=Status.ARCHIVED if restriction == "archived" else Status.ACTIVE,
    )
    brief = IdeaBriefVersion(
        owner_id=OWNER, idea_lineage_root_id=idea.id, based_on_idea_id=idea.id,
        sections=(IdeaBriefSection(index=2, content="Synthetic hypothesis"),),
        egress_policy="local_only" if restriction == "revoked" else "shareable",
    )
    assertion = RelationAssertion(
        owner_id=OWNER, source_id=idea.id, target_id=facet.id,
        source_kind=NodeType.IDEA, target_kind=NodeType.FACET,
        predicate=RelationType.CLASSIFIED_AS, assertion_family_id="classification-family",
        basis="brief_hypothesis", based_on_brief_id=brief.id, based_on_brief_section_index=2,
        based_on_brief_revision=2 if restriction == "stale" else None,
        egress_policy=EgressPolicy.SHAREABLE,
    )
    nodes = [_stored_node(idea), _stored_node(assertion), _stored_brief(brief)]
    if restriction != "unknown":
        nodes.append(_stored_node(facet))
    if restriction == "damaged":
        props = nodes[-1]["record"]["properties"]
        payload = json.loads(props["payload_json"])
        payload.pop("status")
        props.pop("status")
        props["payload_json"] = json.dumps(payload)
    edges = [_edge(*edge) for edge in relation_assertion_structural_edges(assertion)]
    reader = PostgresGraphAdminReadPort(SyntheticAdminDb(nodes, edges).fetch, owner_id=OWNER)
    graph = safe_graph(AdminComposition(reader), reader)[0]["collections"]
    links = [edge for edge in graph["edges"] if edge["relation"] == "CLASSIFIED_AS"]
    if restriction is None:
        assert links == [dict(source_id=idea.id, target_id=facet.id, relation="CLASSIFIED_AS", category="semantic")]
        assert not graph["invalid_relations"]
        assert reader.fetch_relation_assertion(assertion.id, owner_id=OWNER).target_id == facet.id
    else:
        assert not links
        with pytest.raises(GraphReadNotFoundError):
            reader.fetch_relation_assertion(assertion.id, owner_id=OWNER)
        if restriction in {"foreign", "local", "unknown", "archived"}:
            assert facet.id not in json.dumps(graph)


def test_relation_assertion_reads_reuse_one_canonical_snapshot_index():
    nodes, edges, _source, _target, assertion = _relation_fixture()
    reader = PostgresGraphAdminReadPort(SyntheticAdminDb(nodes, edges).fetch, owner_id=OWNER)

    assert reader.fetch_relation_assertion(assertion.id, owner_id=OWNER).relation_assertion_id == assertion.id
    index = reader._assertion_index
    with pytest.raises(GraphReadNotFoundError):
        reader.fetch_relation_assertion("missing-assertion", owner_id=OWNER)

    assert index is not None and reader._assertion_index is index
    reader.invalidate()
    assert reader._assertion_index is None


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


def test_admin_inventory_sql_strips_only_vectors_outside_validation_paths():
    assert "CASE" in _NODE_PAGE
    assert "'superseded'" in _NODE_PAGE and "'archived'" in _NODE_PAGE
    assert "'source','source_revision','content_chunk'" in _NODE_PAGE
    assert "jsonb_array_elements" in _NODE_PAGE
    assert "(n.record->'properties'->'embedding_dimensions')::text" in _NODE_PAGE
    assert "jsonb_build_object" in _NODE_PAGE
    assert "#- '{properties,search_embedding}'" in _NODE_PAGE
    assert "#- '{properties,search_embedding_e5base}'" in _NODE_PAGE
    assert "source_record" not in _EDGE_PAGE
    assert "target_record" not in _EDGE_PAGE

    nodes, edges, _source, _target, _assertion = _relation_fixture()
    rows = SyntheticAdminDb(nodes, edges).fetch(
        _EDGE_PAGE, {"owner_id": OWNER, "after": "", "limit": 1000},
    )
    assert rows
    assert all("source_record" not in row and "target_record" not in row for row in rows)


@pytest.mark.parametrize("corruption", ["wrong_type", "wrong_length"])
def test_admin_inventory_preserves_hidden_vector_validation(corruption):
    hidden = Claim(
        owner_id=OWNER, id="hidden-claim", text="Synthetic hidden claim", confidence=0.7,
        egress_policy=EgressPolicy.SHAREABLE, status=Status.ARCHIVED,
    )
    row = _hidden_with_embedding(hidden)
    vector = row["record"]["properties"]["search_embedding"]
    row["record"]["properties"]["search_embedding"] = {"bad": 1} if corruption == "wrong_type" else vector[:1]
    reader = PostgresGraphAdminReadPort(SyntheticAdminDb([row]).fetch, owner_id=OWNER)

    with pytest.raises(GraphReadNotFoundError):
        reader.inventory()


@pytest.mark.parametrize("corruption", ["wrong_type", "wrong_length"])
def test_admin_inventory_preserves_active_source_vector_validation(corruption):
    source = Source(
        owner_id=OWNER, id="source-with-invalid-vector", title="Synthetic source",
        egress_policy=EgressPolicy.SHAREABLE, status=Status.ACTIVE,
    )
    row = _hidden_with_embedding(source)
    row["record"]["properties"]["status"] = Status.ACTIVE.value
    vector = row["record"]["properties"]["search_embedding"]
    row["record"]["properties"]["search_embedding"] = {"bad": 1} if corruption == "wrong_type" else vector[:1]
    reader = PostgresGraphAdminReadPort(SyntheticAdminDb([row]).fetch, owner_id=OWNER)

    payloads, _edges = reader.inventory()

    assert source.id in payloads
    assert source.id in reader._raw_only_node_ids
    with pytest.raises(GraphReadNotFoundError):
        reader.fetch(source.id, owner_id=OWNER)


def test_private_relationship_is_in_local_reference_checks_but_not_audit():
    nodes = [_stored_node(Claim(owner_id=OWNER, id=i, text=i, confidence=0.5,
                                 egress_policy=EgressPolicy.SHAREABLE)) for i in ("one", "two")]
    restricted = _edge("one", "CITES", "two")
    restricted["edge_record"]["properties"]["egress_policy"] = "local_only"

    def audit(edges):
        reader = PostgresGraphAdminReadPort(SyntheticAdminDb(nodes, edges).fetch, owner_id=OWNER)
        surface = GraphAdminSurface(AdminComposition(reader), reader)
        result = surface.call("audit_graph", {"collection": "edges"}, owner_id=OWNER)
        return result, reader.inventory()[1]

    public, _ = audit([])
    with_hidden, references = audit([restricted])
    assert with_hidden == public
    assert references == (("one", "CITES", "two"),)
    assert audit([_edge("one", "CITES", "two")])[0]["total"] == 1
