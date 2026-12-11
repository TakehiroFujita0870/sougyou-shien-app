from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json

import pytest

from nebula.founder_graph import (
    ContentChunk, EgressPolicy, MaterialKind, Provenance, Source, SourceRevision,
    Status,
)
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_source_decode import SourceChainDecodeError, decode_source_chain_record


OWNER = "owner-fixture"
NOW = datetime(2026, 12, 11, 8, 30, tzinfo=timezone.utc)
URL = "https://example.invalid/source"
BODY = "Synthetic private source body."


def _provenance(target: str, key: str) -> Provenance:
    return Provenance(
        actor="fixture", operation="capture_source", target_id=target,
        source_id="revision-1", occurred_at=NOW, idempotency_key=key,
    )


def _source_chain():
    source = Source(
        owner_id=OWNER, id="source-1", title="合成資料", kind=MaterialKind.WEB,
        locator=URL, current_revision_id="revision-1", revision=1,
        status=Status.ACTIVE, egress_policy=EgressPolicy.LOCAL_ONLY,
        created_at=NOW, provenance=_provenance("source-1", "source-key"),
    )
    revision = SourceRevision(
        owner_id=OWNER, id="revision-1", source_id=source.id, content=BODY,
        revision=1, locator=URL, egress_policy=source.egress_policy,
        status=Status.ACTIVE, retrieved_at=NOW,
        provenance=_provenance("revision-1", "revision-key"),
    )
    chunk = ContentChunk(
        owner_id=OWNER, id="chunk-1", source_revision_id=revision.id, ordinal=0,
        char_start=0, char_end=len(BODY), text=BODY, egress_policy=revision.egress_policy,
        status=Status.ACTIVE, created_at=NOW,
        provenance=_provenance("chunk-1", "chunk-key"),
    )
    return (
        (source, "Source"),
        (revision, "SourceRevision"),
        (chunk, "ContentChunk"),
    )


def _row(value, label, *, searchable=True):
    properties = node_properties(value)
    labels = [label]
    if searchable:
        labels.append("FounderGraphSearchable")
    record = {
        "element_id": f"archive:{value.id}",
        "record_type": "node",
        "labels": labels,
        "properties": properties,
    }
    return {"element_id": record["element_id"], "record": record}


def _rewrite_payload(row, update):
    result = deepcopy(row)
    payload = json.loads(result["record"]["properties"]["payload_json"])
    update(payload)
    result["record"]["properties"]["payload_json"] = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )
    return result


@pytest.mark.parametrize("value,label", _source_chain())
def test_current_node_properties_round_trip_to_exact_domain_value(value, label):
    assert decode_source_chain_record(_row(value, label), owner_id=OWNER) == value


def test_read_nodes_json_text_and_legacy_type_only_label_are_accepted():
    value, label = _source_chain()[1]
    row = _row(value, label, searchable=False)
    row["record"] = json.dumps(row["record"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert decode_source_chain_record(row, owner_id=OWNER) == value


def _add_valid_embedding_metadata(row):
    properties = row["record"]["properties"]
    digest = hashlib.sha256(properties["search_text"].encode("utf-8")).hexdigest()
    properties.update({
        "search_embedding": [0.1, 0.2],
        "embedding_content_hash": digest,
        "embedding_dimensions": 2,
        "embedding_model_id": "fixture-model",
        "embedding_model_revision": "fixture-revision",
        "search_embedding_e5base": [0.3, 0.4],
        "embedding_e5base_content_hash": digest,
        "embedding_e5base_dimensions": 2,
        "embedding_e5base_model_id": "e5base-fixture",
        "embedding_e5base_model_revision": "e5base-revision",
    })
    return row


@pytest.mark.parametrize("value,label", _source_chain())
def test_known_embedding_index_properties_are_allowed_without_domain_mutation(value, label):
    row = _add_valid_embedding_metadata(_row(value, label))
    before = deepcopy(row)
    assert decode_source_chain_record(row, owner_id=OWNER) == value
    assert row == before


def test_payload_json_whitespace_key_order_and_unicode_escaping_are_semantic():
    value, label = _source_chain()[0]
    row = _row(value, label)
    payload = json.loads(row["record"]["properties"]["payload_json"])
    row["record"]["properties"]["payload_json"] = json.dumps(
        payload, ensure_ascii=True, indent=2, sort_keys=False,
    )
    assert decode_source_chain_record(row, owner_id=OWNER) == value


def test_chunk_scalar_projection_properties_are_optional_and_must_match():
    value, label = _source_chain()[2]
    row = _row(value, label)
    row["record"]["properties"].update({
        "ordinal": value.ordinal,
        "char_start": value.char_start,
        "char_end": value.char_end,
    })
    assert decode_source_chain_record(row, owner_id=OWNER) == value

    for name, wrong in (("ordinal", 1), ("char_start", 1), ("char_end", value.char_end + 1)):
        tampered = deepcopy(row)
        tampered["record"]["properties"][name] = wrong
        with pytest.raises(SourceChainDecodeError):
            decode_source_chain_record(tampered, owner_id=OWNER)


@pytest.mark.parametrize(
    "name,value",
    [
        ("search_embedding_v2", [0.1]),
        ("embedding_e5base_extra", "ignored?"),
        ("ordinal", 0),
    ],
)
def test_unknown_or_wrong_type_specific_projection_is_rejected(name, value):
    source, label = _source_chain()[0]
    row = _row(source, label)
    row["record"]["properties"][name] = value
    with pytest.raises(SourceChainDecodeError):
        decode_source_chain_record(row, owner_id=OWNER)


@pytest.mark.parametrize(
    "name,value,extra",
    [
        ("search_embedding", [0.1, float("nan")], {}),
        ("search_embedding", [0.1], {"embedding_dimensions": 2}),
        ("embedding_content_hash", "0" * 64, {}),
        ("embedding_dimensions", 0, {}),
        ("embedding_model_id", "", {}),
    ],
)
def test_known_embedding_metadata_still_fails_on_invalid_or_tampered_values(name, value, extra):
    source, label = _source_chain()[0]
    row = _add_valid_embedding_metadata(_row(source, label))
    row["record"]["properties"].update(extra)
    row["record"]["properties"][name] = value
    with pytest.raises(SourceChainDecodeError):
        decode_source_chain_record(row, owner_id=OWNER)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda row: row.update(element_id="different-element"),
        lambda row: row["record"].update(record_type="relationship"),
        lambda row: row["record"].update(labels=["Asset"]),
        lambda row: row["record"].update(labels=["SourceRevision", "Unexpected"]),
        lambda row: row["record"]["properties"].update(owner_id="other-owner"),
        lambda row: row["record"]["properties"].update(node_type="source"),
        lambda row: row["record"]["properties"].update(status="archived"),
        lambda row: row["record"]["properties"].update(egress_policy="shareable"),
        lambda row: row["record"]["properties"].update(revision=99),
        lambda row: row["record"]["properties"].update(source_id="other-source"),
        lambda row: row["record"]["properties"].update(unexpected="not-serialized"),
    ],
    ids=[
        "element-id", "record-kind", "wrong-type-label", "unknown-label",
        "owner", "node-type", "status", "egress", "revision", "typed-reference",
        "unknown-property",
    ],
)
def test_scalar_envelope_and_typed_references_must_match_payload(mutate):
    value, label = _source_chain()[1]
    row = _row(value, label)
    mutate(row)
    with pytest.raises(SourceChainDecodeError):
        decode_source_chain_record(row, owner_id=OWNER)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda payload: payload.update(unexpected_field="not-serialized"),
        lambda payload: payload.update(status="unknown-status"),
        lambda payload: payload.update(egress_policy="unknown-policy"),
        lambda payload: payload.update(retrieved_at="2026-12-11T08:30:00"),
        lambda payload: payload.update(content_hash="0" * 64),
    ],
    ids=["unknown-field", "unknown-status", "unknown-egress", "naive-time", "content-hash"],
)
def test_revision_payload_fails_closed(mutate):
    value, label = _source_chain()[1]
    row = _rewrite_payload(_row(value, label), mutate)
    with pytest.raises(SourceChainDecodeError):
        decode_source_chain_record(row, owner_id=OWNER)


def test_chunk_payload_rejects_hash_mismatch():
    value, label = _source_chain()[2]
    row = _rewrite_payload(_row(value, label), lambda payload: payload.update(text_hash="0" * 64))
    with pytest.raises(SourceChainDecodeError):
        decode_source_chain_record(row, owner_id=OWNER)


def test_source_and_chunk_typed_reference_properties_must_match_payload():
    source, source_label = _source_chain()[0]
    source_row = _row(source, source_label)
    source_row["record"]["properties"]["current_revision_id"] = "other-revision"
    with pytest.raises(SourceChainDecodeError):
        decode_source_chain_record(source_row, owner_id=OWNER)

    chunk, chunk_label = _source_chain()[2]
    chunk_row = _row(chunk, chunk_label)
    chunk_row["record"]["properties"]["source_revision_id"] = "other-revision"
    with pytest.raises(SourceChainDecodeError):
        decode_source_chain_record(chunk_row, owner_id=OWNER)


def test_source_payload_rejects_duplicate_json_keys_and_unknown_enum():
    value, label = _source_chain()[0]
    row = _row(value, label)
    raw = row["record"]["properties"]["payload_json"]
    row["record"]["properties"]["payload_json"] = raw.replace("{", '{"owner_id":"other-owner",', 1)
    with pytest.raises(SourceChainDecodeError):
        decode_source_chain_record(row, owner_id=OWNER)

    row = _rewrite_payload(
        _row(value, label), lambda payload: payload.update(kind="unknown-material-kind"),
    )
    with pytest.raises(SourceChainDecodeError):
        decode_source_chain_record(row, owner_id=OWNER)


def test_invalid_payload_error_never_echoes_source_body_or_url():
    value, label = _source_chain()[1]
    row = _rewrite_payload(_row(value, label), lambda payload: payload.update(content_hash="0" * 64))
    with pytest.raises(SourceChainDecodeError) as error:
        decode_source_chain_record(row, owner_id=OWNER)
    assert BODY not in str(error.value)
    assert URL not in str(error.value)


@pytest.mark.parametrize(
    "row,owner",
    [
        ({"element_id": "archive:x", "record": {}}, OWNER),
        (_row(_source_chain()[0][0], "Source"), " owner-fixture "),
        (_row(_source_chain()[0][0], "Source"), "another-owner"),
    ],
    ids=["bad-envelope", "noncanonical-owner-input", "owner-mismatch"],
    ids=["bad-envelope", "noncanonical-owner-input", "owner-mismatch"],
)
def test_invalid_read_nodes_row_or_expected_owner_is_rejected(row, owner):
    with pytest.raises(SourceChainDecodeError):
        decode_source_chain_record(row, owner_id=owner)
