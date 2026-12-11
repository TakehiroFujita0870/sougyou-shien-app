from __future__ import annotations

import json

import pytest

from nebula.founder_graph import Asset, EgressPolicy, NodeType, PersonAsset, RelationAssertion, RelationType, Status
from nebula.founder_graph_mcp import McpReadError, McpReadSurface
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_mcp_read import PostgresGraphReadPort
from nebula.founder_graph_read import GraphReadNotFoundError, GraphReadUnavailableError


OWNER = "owner-fixture"


def asset(identity="asset-one", *, owner=OWNER, name="Synthetic asset", egress=EgressPolicy.SHAREABLE,
          details=None, status=Status.ACTIVE, revision=1, supersedes_id=None):
    return Asset(
        owner_id=owner, id=identity, name=name, description="Synthetic description",
        egress_policy=egress, details=details or {}, status=status,
        revision=revision, supersedes_id=supersedes_id,
    )


def person_asset(identity="person-asset-one", *, owner=OWNER, name="Synthetic person asset",
                 revision=1, supersedes_id=None):
    return PersonAsset(
        owner_id=owner, id=identity, name=name, egress_policy=EgressPolicy.SHAREABLE,
        revision=revision, supersedes_id=supersedes_id,
    )


def row_for(value, *, element_id=None):
    properties = node_properties(value)
    return {
        "element_id": element_id or f"archive:{value.id}",
        "labels": [type(value).__name__],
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


def port_for(rows, calls=None, *, owner=OWNER):
    calls = calls if calls is not None else []

    def fetch(sql, params):
        calls.append((sql, dict(params)))
        return rows

    return PostgresGraphReadPort(fetch, owner_id=owner), calls


def assert_not_found(port, identity="asset-one"):
    with pytest.raises(McpReadError) as error:
        McpReadSurface(port).call("fetch", {"id": identity}, owner_id=OWNER)
    assert error.value.code == "not_found"
    assert identity not in error.value.message


def test_fetch_uses_mcp_allowlist_for_a_real_shareable_asset_and_one_parameterized_read():
    value = asset()
    port, calls = port_for([row_for(value)])

    result = McpReadSurface(port).call("fetch", {"id": value.id}, owner_id=OWNER)

    assert result["id"] == value.id
    assert result["kind"] == "asset"
    assert result["fields"] == {
        "name": value.name,
        "kind": "knowledge",
        "home_category": "strength",
        "description": value.description,
        "status": "active",
    }
    assert "owner_id" not in result["fields"]
    assert "egress_policy" not in result["fields"]
    assert "details" not in result["fields"]
    assert "provenance" not in result["fields"]
    assert len(calls) == 1
    sql, params = calls[0]
    assert "WITH RECURSIVE" in sql
    assert "LIMIT 2" in sql
    assert "%(owner_id)s" in sql and "%(node_id)s" in sql
    assert value.id not in sql
    assert params["owner_id"] == OWNER
    assert params["node_id"] == value.id


def test_private_asset_has_no_mcp_existence_projection():
    value = asset(egress=EgressPolicy.LOCAL_ONLY, details={"private_notes": "synthetic secret"})
    port, _ = port_for([row_for(value)])

    with pytest.raises(McpReadError) as captured:
        McpReadSurface(port).call("fetch", {"id": value.id}, owner_id=OWNER)
    error = captured.value

    assert error.code == "not_found"
    assert value.id not in error.message
    assert "synthetic secret" not in error.message


def test_other_owner_is_not_queried_and_foreign_rows_fail_closed():
    calls = []
    port, _ = port_for([], calls)
    with pytest.raises(GraphReadNotFoundError):
        port.fetch("asset-one", owner_id="other-owner")
    assert calls == []

    foreign = row_for(asset(owner="other-owner"))
    port, _ = port_for([foreign])
    assert_not_found(port)


def test_deleted_and_superseded_asset_versions_are_not_fetchable():
    archived = asset(status=Status.ARCHIVED)
    assert_not_found(port_for([row_for(archived)])[0])

    root = asset()
    current = root.revise(id="asset-current", name="Current asset")
    old_port, _ = port_for([row_for(root), row_for(current)])
    assert_not_found(old_port)


def test_person_asset_fetch_uses_payload_kind_and_resolves_its_complete_chain():
    root = person_asset()
    current = root.revise(id="person-asset-current", name="Current person asset")
    root_properties = node_properties(root)
    assert "kind" not in root_properties
    assert json.loads(root_properties["payload_json"])["kind"] == "person"
    port, calls = port_for([row_for(root), row_for(current)])

    with pytest.raises(GraphReadNotFoundError):
        port.fetch(root.id, owner_id=OWNER)
    result = McpReadSurface(port).call("fetch", {"id": current.id}, owner_id=OWNER)
    assert result["id"] == current.id
    assert result["fields"] == {"name": current.name, "status": "active"}
    assert "current_node.p->>'kind'" not in calls[0][0]


@pytest.mark.parametrize("family", [
    lambda root: (root, root.revise(id="person-asset-child-a"), root.revise(id="person-asset-child-b")),
    lambda root: (root, person_asset(identity="person-asset-gap", revision=3, supersedes_id=root.id)),
])
def test_person_asset_branches_and_revision_gaps_are_not_current(family):
    root = person_asset()
    records = family(root)
    port, _ = port_for([row_for(item) for item in records])

    with pytest.raises(GraphReadNotFoundError):
        port.fetch(records[-1].id, owner_id=OWNER)


@pytest.mark.parametrize("family", [
    lambda root: (root, root.revise(id="asset-child-a"), root.revise(id="asset-child-b")),
    lambda root: (root, asset(identity="asset-gap", revision=3, supersedes_id=root.id)),
])
def test_asset_branches_and_revision_gaps_are_not_current(family):
    root = asset()
    records = family(root)
    target = records[-1]
    port, _ = port_for([row_for(item) for item in records])

    with pytest.raises(GraphReadNotFoundError):
        port.fetch(target.id, owner_id=OWNER)


@pytest.mark.parametrize("depth", [128, "0"])
def test_family_depth_bound_rejects_truncated_or_malformed_rows(depth):
    value = asset()
    row = row_for(value)
    row["depth"] = depth

    assert_not_found(port_for([row])[0])


def test_family_row_bound_rejects_overflow_before_decoding():
    rows = [row_for(asset()) for _ in range(1001)]

    assert_not_found(port_for(rows)[0])


def test_duplicate_ids_and_payload_metadata_mismatch_fail_closed():
    value = asset()
    duplicate = [row_for(value), row_for(value, element_id="runtime:duplicate")]
    assert_not_found(port_for(duplicate)[0])

    mismatch = row_for(value)
    payload = json.loads(mismatch["payload_json"])
    payload["id"] = "payload-other"
    mismatch["payload_json"] = json.dumps(payload)
    assert_not_found(port_for([mismatch])[0])


def test_unimplemented_mcp_reads_are_unavailable_and_relation_fetch_is_not_a_false_success():
    port, _ = port_for([row_for(asset())])
    surface = McpReadSurface(port)
    for tool_name, arguments in (
        ("search", {"query": "synthetic"}),
        ("fetch_idea_brief", {"idea_id": "idea-one"}),
        ("search_facets", {"query": "synthetic"}),
    ):
        with pytest.raises(McpReadError) as error:
            surface.call(tool_name, arguments, owner_id=OWNER)
        assert error.value.code == "unavailable"

    with pytest.raises(GraphReadUnavailableError):
        port.fetch_relation_assertion("relation-one", owner_id=OWNER)

    errors = []
    for identity, egress in (
        ("relation-private", EgressPolicy.LOCAL_ONLY),
        ("relation-shareable", EgressPolicy.SHAREABLE),
    ):
        assertion = RelationAssertion(
            owner_id=OWNER, id=identity, source_id="idea-one", target_id="asset-one",
            source_kind=NodeType.IDEA, target_kind=NodeType.ASSET,
            predicate=RelationType.REUSES, assertion_family_id="family-one",
            egress_policy=egress,
        )
        relation_port, _ = port_for([row_for(assertion)])
        with pytest.raises(McpReadError) as relation_error:
            McpReadSurface(relation_port).call("fetch", {"id": assertion.id}, owner_id=OWNER)
        errors.append((relation_error.value.code, relation_error.value.message))
    assert errors == [("not_found", "The requested graph result was not found.")] * 2

    missing_port, _ = port_for([])
    with pytest.raises(McpReadError) as missing_error:
        McpReadSurface(missing_port).call("fetch", {"id": "relation-missing"}, owner_id=OWNER)
    assert (missing_error.value.code, missing_error.value.message) == errors[0]


def test_database_error_is_mapped_without_returning_driver_details():
    def fail(_sql, _params):
        raise RuntimeError("synthetic connection secret")

    port = PostgresGraphReadPort(fail, owner_id=OWNER)
    with pytest.raises(McpReadError) as error:
        McpReadSurface(port).call("fetch", {"id": "asset-one"}, owner_id=OWNER)
    assert error.value.code == "unavailable"
    assert "synthetic connection secret" not in error.value.message
