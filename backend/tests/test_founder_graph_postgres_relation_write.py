from __future__ import annotations

from datetime import datetime, timezone

import pytest

from nebula.founder_graph import (
    EgressPolicy,
    NodeType,
    RelationAssertion,
    RelationType,
    RelationshipStatus,
    Status,
)
from nebula.founder_graph_candidate_job_processor import RelationCandidateJobProcessor
from nebula.founder_graph_neo4j_write import PersistedNodeReference
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_relation_write import (
    PostgresRelationWriteService,
    _EVIDENCE_EDGE_ROWS,
    _assertion_from_row,
)
from nebula.founder_graph_write import GraphWriteError


OWNER = "owner-postgres-relation-test"


def _assertion() -> RelationAssertion:
    instant = datetime(2026, 12, 1, tzinfo=timezone.utc)
    return RelationAssertion(
        id="assertion-postgres-test",
        owner_id=OWNER,
        source_id="idea-postgres-test",
        source_kind=NodeType.IDEA,
        target_id="asset-postgres-test",
        target_kind=NodeType.ASSET,
        predicate=RelationType.REUSES,
        assertion_family_id="family-postgres-test",
        status=RelationshipStatus.PROPOSED,
        basis="brief_hypothesis",
        based_on_brief_id="brief-postgres-test",
        based_on_brief_revision=1,
        based_on_brief_quote_start=3,
        based_on_brief_quote_end=12,
        valid_from=instant,
    )


def test_relation_assertion_read_reuses_canonical_persisted_decoder():
    assertion = _assertion()
    payload = {
        "id": assertion.id,
        "owner_id": OWNER,
        "node_type": NodeType.RELATION_ASSERTION.value,
        "revision": assertion.revision,
        "status": assertion.status.value,
        "assertion_family_id": assertion.assertion_family_id,
        "supersedes_id": assertion.supersedes_id,
        "payload_json": node_properties(assertion)["payload_json"],
    }

    decoded = _assertion_from_row(payload, owner_id=OWNER)

    assert decoded == assertion


def test_generic_endpoint_reference_preserves_private_policy_and_rejects_mismatch():
    writer = object.__new__(PostgresRelationWriteService)
    writer.owner_id = OWNER
    payload = {
        "id": "facet-private",
        "owner_id": OWNER,
        "status": Status.ACTIVE.value,
        "egress_policy": EgressPolicy.LOCAL_ONLY.value,
    }
    properties = {
        "id": "facet-private",
        "owner_id": OWNER,
        "revision": 0,
        "status": Status.ACTIVE.value,
        "egress_policy": EgressPolicy.LOCAL_ONLY.value,
        "payload_json": payload,
    }

    reference = writer._endpoint_reference(NodeType.FACET, properties, ["Facet"])

    assert isinstance(reference, PersistedNodeReference)
    assert reference.status is Status.ACTIVE
    assert reference.egress_policy is EgressPolicy.LOCAL_ONLY
    assert reference.fields["egress_policy"] == "local_only"
    with pytest.raises(GraphWriteError, match="policy differs"):
        writer._endpoint_reference(
            NodeType.FACET,
            {**properties, "egress_policy": EgressPolicy.SHAREABLE.value},
            ["Facet"],
        )


def test_candidate_processor_prefers_bounded_typed_getters_over_nodes_scan():
    class Writes:
        owner_id = OWNER

        def get_current_idea_id(self, root_id):
            assert root_id == "idea-root"
            return "idea-current"

        def get_relation_assertion_family(self, family_id):
            assert family_id == "family-current"
            return ("bounded-family",)

        def nodes(self):
            raise AssertionError("the Postgres path must not scan every owner node")

    processor = RelationCandidateJobProcessor(
        jobs=object(), writes=Writes(), brief_store=None, worker_id="worker",
    )

    assert processor._current_idea_id("idea-root") == "idea-current"
    assert processor._relation_family("family-current") == ("bounded-family",)


def test_evidence_grounding_query_allows_legacy_ownerless_edges_and_excludes_foreign_edges():
    edge_owner_filter = (
        "e.record->'properties'->>'owner_id' IS NULL\n"
        "       OR e.record->'properties'->>'owner_id'=%s"
    )

    assert edge_owner_filter in _EVIDENCE_EDGE_ROWS
    assert _EVIDENCE_EDGE_ROWS.count("e.record->'properties'->>'owner_id'=%s") == 1
