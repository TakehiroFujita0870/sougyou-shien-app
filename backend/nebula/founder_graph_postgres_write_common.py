"""Shared append-only runtime delta persistence for new Idea write ports."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from hashlib import sha256
import json
from typing import Any

from .founder_graph_postgres_asset_write import (
    _INSERT_NODE,
    _INSERT_RECEIPT,
    _INSERT_RELATIONSHIP,
    _SELECT_ID_COLLISIONS,
    _SELECT_NODE_ELEMENT_COLLISIONS,
    _SELECT_RELATIONSHIP_COLLISIONS,
    _node_record,
    _receipt_json,
    _runtime_element_id,
)
from .founder_graph_write import AuditEvent, GraphWriteError, WriteReceipt


def runtime_node_record(owner_id: str, identity: str, labels: Sequence[str], properties: Mapping[str, Any]) -> dict[str, Any]:
    if (
        not isinstance(owner_id, str) or not owner_id
        or not isinstance(identity, str) or not identity
        or not isinstance(properties, Mapping)
        or properties.get("owner_id") != owner_id or properties.get("id") != identity
        or not isinstance(labels, (tuple, list)) or not labels
        or any(not isinstance(label, str) or not label for label in labels)
        or len(labels) != len(set(labels))
    ):
        raise GraphWriteError("runtime node record is invalid")
    element_id = _runtime_element_id("node", owner_id, identity)
    return _node_record(element_id, labels, properties)


def runtime_audit_record(owner_id: str, audit: AuditEvent, *, revision: int) -> dict[str, Any]:
    if (
        not isinstance(audit, AuditEvent) or audit.owner_id != owner_id
        or type(revision) is not int or revision < 0
    ):
        raise GraphWriteError("runtime audit record is invalid")
    identity = "audit_" + sha256(f"{owner_id}:{audit.idempotency_key}".encode("utf-8")).hexdigest()[:32]
    return runtime_node_record(owner_id, identity, ("FounderGraphAudit",), {
        "id": identity,
        "owner_id": owner_id,
        "actor": audit.actor,
        "operation": audit.operation,
        "target_id": audit.target_id,
        "target_type": audit.target_type,
        "revision": revision,
        "idempotency_key": audit.idempotency_key,
        "payload_fingerprint": audit.payload_fingerprint,
    })


def append_runtime_delta(
    cursor: Any,
    owner_id: str,
    *,
    nodes: Sequence[Mapping[str, Any]],
    relationships: Sequence[Mapping[str, Any]],
    receipt: WriteReceipt,
    audit: AuditEvent,
) -> None:
    """Append a typed command delta, audit and receipt into the caller's transaction.

    The caller must already hold `nebula-write:<owner>` in READ COMMITTED and
    must roll back if any exception escapes. The helper never commits.
    """
    if (
        not isinstance(owner_id, str) or not owner_id.strip()
        or not isinstance(receipt, WriteReceipt) or receipt.replayed
        or not isinstance(audit, AuditEvent)
        or audit.owner_id != owner_id or audit.operation != receipt.operation
        or audit.target_id != receipt.target_id or audit.target_type != receipt.target_type
        or audit.idempotency_key != receipt.idempotency_key
        or not isinstance(audit.payload_fingerprint, str) or len(audit.payload_fingerprint) != 64
    ):
        raise GraphWriteError("runtime command delta is inconsistent")
    node_records = [dict(record) for record in nodes]
    node_records.append(runtime_audit_record(owner_id, audit, revision=receipt.revision))
    logical_ids: list[str] = []
    element_ids: list[str] = []
    for record in node_records:
        props = record.get("properties")
        if (
            record.get("record_type") != "node"
            or not isinstance(record.get("element_id"), str)
            or not isinstance(props, Mapping)
            or props.get("owner_id") != owner_id
            or not isinstance(props.get("id"), str) or not props.get("id")
        ):
            raise GraphWriteError("runtime node delta is invalid")
        logical_ids.append(props["id"])
        element_ids.append(record["element_id"])
    if len(logical_ids) != len(set(logical_ids)) or len(element_ids) != len(set(element_ids)):
        raise GraphWriteError("runtime node delta contains duplicate identities")

    edge_records = [dict(record) for record in relationships]
    edge_ids: list[str] = []
    edge_element_ids: list[str] = []
    for record in edge_records:
        props = record.get("properties")
        if (
            record.get("record_type") != "relationship"
            or not isinstance(record.get("element_id"), str)
            or not isinstance(record.get("type"), str) or not record.get("type")
            or not isinstance(record.get("start_node_element_id"), str)
            or not isinstance(record.get("end_node_element_id"), str)
            or not isinstance(props, Mapping)
            or props.get("owner_id") != owner_id
            or props.get("id") != record["element_id"]
        ):
            raise GraphWriteError("runtime relationship delta is invalid")
        edge_ids.append(props["id"])
        edge_element_ids.append(record["element_id"])
    if len(edge_ids) != len(set(edge_ids)) or len(edge_element_ids) != len(set(edge_element_ids)):
        raise GraphWriteError("runtime relationship delta contains duplicate identities")

    cursor.execute(_SELECT_ID_COLLISIONS, (owner_id, logical_ids))
    if cursor.fetchall():
        raise GraphWriteError("runtime node id is already registered")
    cursor.execute(_SELECT_NODE_ELEMENT_COLLISIONS, (element_ids,))
    if cursor.fetchall():
        raise GraphWriteError("runtime node element id is already registered")
    if edge_records:
        cursor.execute(_SELECT_RELATIONSHIP_COLLISIONS, (edge_element_ids, owner_id, edge_ids))
        if cursor.fetchall():
            raise GraphWriteError("runtime relationship id is already registered")
        new_endpoints = set(element_ids)
        external_endpoints = sorted({
            endpoint
            for record in edge_records
            for endpoint in (record["start_node_element_id"], record["end_node_element_id"])
            if endpoint not in new_endpoints
        })
        if external_endpoints:
            cursor.execute(_SELECT_NODE_ELEMENT_COLLISIONS, (external_endpoints,))
            existing = {row[0] for row in cursor.fetchall()}
            if existing != set(external_endpoints):
                raise GraphWriteError("runtime relationship endpoint is missing")

    for record in node_records:
        cursor.execute(_INSERT_NODE, (
            record["element_id"],
            json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False),
        ))
    for record in edge_records:
        cursor.execute(_INSERT_RELATIONSHIP, (
            record["element_id"],
            json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False),
        ))
    cursor.execute(_INSERT_RECEIPT, (
        owner_id,
        receipt.idempotency_key,
        receipt.operation,
        audit.payload_fingerprint,
        json.dumps(_receipt_json(receipt), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False),
    ))


__all__ = ["append_runtime_delta", "runtime_audit_record", "runtime_node_record"]
