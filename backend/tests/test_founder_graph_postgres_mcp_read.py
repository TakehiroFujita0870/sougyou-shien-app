from __future__ import annotations

import json

import pytest

from nebula.founder_graph import Asset, Claim, EgressPolicy, NodeType, PersonAsset, RelationAssertion, RelationType, Status
from nebula.founder_graph_mcp import McpReadError, McpReadSurface
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_mcp_read import PostgresGraphReadPort
from nebula.founder_graph_read import GraphReadError, GraphReadNotFoundError, GraphReadUnavailableError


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


def claim(identity="claim-one", *, owner=OWNER, egress=EgressPolicy.SHAREABLE):
    return Claim(
        owner_id=owner, id=identity, text="Synthetic claim", confidence=0.8,
        egress_policy=egress,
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


def port_for_families(families, calls=None, *, owner=OWNER):
    calls = calls if calls is not None else []

    def fetch(sql, params):
        calls.append((sql, dict(params)))
        if "node_ids" in params:
            return [
                {"seed_id": seed, **row}
                for seed in params["node_ids"]
                for row in families.get(seed, ())
                if row.get("id") == seed
            ]
        return families.get(params["node_id"], ())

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


def test_fetch_many_deduplicates_requested_ids_and_uses_one_bounded_batch_query():
    first = claim("claim-first")
    second = claim("claim-second")
    families = {
        first.id: [row_for(first)],
        second.id: [row_for(second)],
    }
    calls = []

    def fetch(sql, params):
        calls.append((sql, dict(params)))
        assert "%(node_ids)s::text[]" in sql
        return [
            {"seed_id": seed, **row}
            for seed in params["node_ids"]
            for row in families.get(seed, ())
        ]

    port = PostgresGraphReadPort(fetch, owner_id=OWNER)

    result = port.fetch_many([first.id, second.id, first.id], owner_id=OWNER)

    assert set(result) == {first.id, second.id}
    assert result[first.id].id == first.id
    assert result[second.id].id == second.id
    assert len(calls) == 1
    assert calls[0][1]["node_ids"] == [first.id, second.id]
    assert calls[0][1]["target_limit"] == 2


def test_fetch_many_checks_each_revision_family_as_its_own_seed():
    root = asset("asset-root")
    current = root.revise(id="asset-current", name="Current asset")
    family = [row_for(root), row_for(current)]
    port, calls = port_for_families({root.id: family, current.id: family})

    result = port.fetch_many([root.id, current.id], owner_id=OWNER)

    assert set(result) == {current.id}
    assert result[current.id].id == current.id
    assert len(calls) == 3
    assert calls[0][1]["node_ids"] == [root.id, current.id]
    assert [call[1]["node_id"] for call in calls[1:]] == [root.id, current.id]


def test_fetch_many_matches_single_fetch_for_private_stale_branched_and_malformed_rows():
    visible = asset("asset-visible")
    private = asset("asset-private", egress=EgressPolicy.LOCAL_ONLY)
    archived = asset("asset-archived", status=Status.ARCHIVED)
    root = asset("asset-branch-root")
    branch_a = root.revise(id="asset-branch-a")
    branch_b = root.revise(id="asset-branch-b")
    malformed = row_for(asset("asset-malformed"))
    malformed_payload = json.loads(malformed["payload_json"])
    malformed_payload["id"] = "other-id"
    malformed["payload_json"] = json.dumps(malformed_payload)
    families = {
        visible.id: [row_for(visible)],
        private.id: [row_for(private)],
        archived.id: [row_for(archived)],
        branch_a.id: [row_for(root), row_for(branch_a), row_for(branch_b)],
        "asset-malformed": [malformed],
    }
    identities = list(families)
    port, _calls = port_for_families(families)

    result = port.fetch_many(identities, owner_id=OWNER)

    assert set(result) == {visible.id, private.id}
    for identity in identities:
        single_port, _ = port_for_families(families)
        try:
            single_port.fetch(identity, owner_id=OWNER)
        except GraphReadNotFoundError:
            assert identity not in result
        else:
            assert identity in result


def test_fetch_many_rejects_bad_owner_and_oversized_inputs_before_database_access():
    calls = []

    def fetch(sql, params):
        calls.append((sql, dict(params)))
        return ()

    port = PostgresGraphReadPort(fetch, owner_id=OWNER)
    with pytest.raises(GraphReadNotFoundError):
        port.fetch_many(["asset-one"], owner_id="other-owner")
    with pytest.raises(GraphReadError):
        port.fetch_many(["asset-one"] * 51, owner_id=OWNER)
    with pytest.raises(GraphReadError):
        port.fetch_many(["   "], owner_id=OWNER)
    assert calls == []


def test_fetch_many_database_error_is_not_swallowed_or_exposed():
    def fail(_sql, _params):
        raise RuntimeError("synthetic connection secret")

    port = PostgresGraphReadPort(fail, owner_id=OWNER)
    with pytest.raises(GraphReadUnavailableError) as error:
        port.fetch_many(["asset-one"], owner_id=OWNER)
    assert "synthetic connection secret" not in str(error.value)


def test_fetch_many_sql_bounds_rows_per_seed_and_keeps_ids_parameterized():
    value = claim()
    port, calls = port_for_families({value.id: [row_for(value)]})

    port.fetch_many([value.id], owner_id=OWNER)

    sql, params = calls[0]
    assert "WITH requested(seed_id)" in sql
    assert "CROSS JOIN LATERAL" in sql
    assert "LIMIT %(target_limit)s" in sql
    assert "%(owner_id)s" in sql and "%(node_ids)s::text[]" in sql
    assert value.id not in sql
    assert params["node_ids"] == [value.id]
    assert params["target_limit"] == 2
