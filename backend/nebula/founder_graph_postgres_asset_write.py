"""Owner-scoped append-only Postgres adapter for Asset commands.

The caller supplies a DB-API cursor inside its transaction and owns commit or
rollback. This adapter adds a savepoint so a caught command failure cannot
leave a partial append in that transaction. It only writes Assets.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from hashlib import sha256
import json
from typing import Any

from .founder_graph import Asset, NodeType
from .founder_graph_lifecycle_resolver import decode_asset_lifecycle_record
from .founder_graph_neo4j_codec import node_properties
from .founder_graph_write import (
    GraphWriteError,
    InMemoryGraphWriteService,
    NodeAlreadyExistsError,
    WriteReceipt,
)

_SELECT_RECEIPT = """SELECT operation,fingerprint,receipt::text
FROM nebula_graph.runtime_receipts WHERE owner_id=%s AND idempotency_key=%s"""
_SELECT_AUDIT = """SELECT element_id,record::text FROM nebula_graph.read_nodes
WHERE record->'properties'->>'owner_id'=%s
AND (record->'labels') ? 'FounderGraphAudit'
AND record->'properties'->>'idempotency_key'=%s ORDER BY element_id"""
_SELECT_ASSETS = """SELECT element_id,record::text FROM nebula_graph.read_nodes
WHERE record->'properties'->>'owner_id'=%s
AND record->'properties'->>'node_type'='asset' ORDER BY element_id"""
_SELECT_ID_COLLISIONS = """SELECT record->'properties'->>'id' FROM nebula_graph.read_nodes
WHERE record->'properties'->>'owner_id'=%s
AND record->'properties'->>'id'=ANY(%s::text[])"""
_SELECT_NODE_ELEMENT_COLLISIONS = """SELECT element_id FROM nebula_graph.read_nodes
WHERE element_id=ANY(%s::text[])"""
_SELECT_RELATIONSHIP_COLLISIONS = """SELECT element_id FROM nebula_graph.read_relationships
WHERE element_id=ANY(%s::text[]) OR (record->'properties'->>'owner_id'=%s
AND record->'properties'->>'id'=ANY(%s::text[]))"""
_INSERT_NODE = "INSERT INTO nebula_graph.runtime_nodes(element_id,record) VALUES(%s,%s::jsonb)"
_INSERT_RELATIONSHIP = "INSERT INTO nebula_graph.runtime_relationships(element_id,record) VALUES(%s,%s::jsonb)"
_INSERT_RECEIPT = """INSERT INTO nebula_graph.runtime_receipts
(owner_id,idempotency_key,operation,fingerprint,receipt) VALUES(%s,%s,%s,%s,%s::jsonb)"""
_SELECT_ISOLATION = "SELECT current_setting('transaction_isolation')"


def _json_object(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str):
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else None
    return None


def _field(row: Any, index: int, name: str) -> Any:
    return row.get(name) if isinstance(row, Mapping) else row[index]


def _receipt_json(receipt: WriteReceipt) -> dict[str, Any]:
    return {
        "operation": receipt.operation,
        "target_id": receipt.target_id,
        "target_type": receipt.target_type,
        "revision": receipt.revision,
        "idempotency_key": receipt.idempotency_key,
        "replayed": receipt.replayed,
        "source_revision_id": receipt.source_revision_id,
        "content_chunk_ids": list(receipt.content_chunk_ids),
    }


def _decode_receipt(raw: Any, *, key: str) -> WriteReceipt:
    value = _json_object(raw)
    if value is None:
        raise GraphWriteError("persisted Asset receipt is invalid")
    operation, target_id, target_type, revision = (
        value.get("operation"), value.get("target_id"), value.get("target_type"), value.get("revision")
    )
    chunks = value.get("content_chunk_ids", [])
    if (
        not all(isinstance(item, str) and item for item in (operation, target_id, target_type))
        or type(revision) is not int or revision < 0
        or value.get("idempotency_key") != key
        or type(value.get("replayed", False)) is not bool
        or (value.get("source_revision_id") is not None and not isinstance(value.get("source_revision_id"), str))
        or not isinstance(chunks, (list, tuple))
        or not all(isinstance(item, str) and item for item in chunks)
    ):
        raise GraphWriteError("persisted Asset receipt is invalid")
    return WriteReceipt(
        operation, target_id, target_type, revision, key,
        replayed=value.get("replayed", False),
        source_revision_id=value.get("source_revision_id"),
        content_chunk_ids=tuple(chunks),
    )


def _audit_receipt(record: Any, *, owner_id: str, key: str) -> tuple[str, WriteReceipt]:
    envelope = _json_object(record)
    props = _json_object(envelope.get("properties")) if envelope else None
    if (
        envelope is None or props is None or envelope.get("record_type") != "node"
        or not isinstance(envelope.get("labels"), (list, tuple))
        or "FounderGraphAudit" not in envelope["labels"]
        or props.get("owner_id") != owner_id or props.get("idempotency_key") != key
    ):
        raise GraphWriteError("persisted Asset audit is invalid")
    operation, target_id, target_type, fingerprint = (
        props.get("operation"), props.get("target_id"), props.get("target_type"), props.get("payload_fingerprint")
    )
    revision = props.get("revision")
    if (
        not all(isinstance(item, str) and item for item in (operation, target_id, target_type, fingerprint))
        or len(fingerprint) != 64 or type(revision) is not int or revision < 0
    ):
        raise GraphWriteError("persisted Asset audit is invalid")
    return fingerprint, WriteReceipt(operation, target_id, target_type, revision, key)


def _asset_from_record(element_id: str, raw: Any, *, owner_id: str) -> tuple[Asset, str]:
    envelope = _json_object(raw)
    props = _json_object(envelope.get("properties")) if envelope else None
    labels = envelope.get("labels") if envelope else None
    payload = _json_object(props.get("payload_json")) if props else None
    if (
        envelope is None or envelope.get("record_type") != "node"
        or envelope.get("element_id") != element_id
        or not isinstance(labels, (list, tuple)) or "Asset" not in labels
        or props is None or payload is None
        or props.get("owner_id") != owner_id or props.get("node_type") != "asset"
        or not isinstance(props.get("id"), str) or not props["id"]
    ):
        raise GraphWriteError("persisted Asset history is invalid")
    expected: dict[str, Any] = {"owner_id": owner_id, "expected_id": props["id"], "allow_legacy_initial_row": True}
    if "revision" in props:
        expected["expected_revision"] = props["revision"]
    if "supersedes_id" in props:
        expected["expected_supersedes_id"] = props["supersedes_id"]
    try:
        asset = decode_asset_lifecycle_record(payload, **expected)
    except (TypeError, ValueError):
        raise GraphWriteError("persisted Asset history is invalid") from None
    if (
        asset.node_type is not NodeType.ASSET
        or (props.get("status") is not None and props["status"] != asset.status.value)
        or (props.get("egress_policy") is not None and props["egress_policy"] != asset.egress_policy.value)
        or (asset.supersedes_id is not None and props.get("supersedes_id") != asset.supersedes_id)
    ):
        raise GraphWriteError("persisted Asset history is inconsistent")
    return asset, element_id


def _runtime_element_id(kind: str, owner_id: str, identity: str) -> str:
    digest = sha256(f"{owner_id}\0{identity}".encode("utf-8")).hexdigest()
    return f"runtime-{kind}:{digest}"


def _node_record(element_id: str, labels: Sequence[str], properties: Mapping[str, Any]) -> dict[str, Any]:
    return {"element_id": element_id, "record_type": "node", "labels": list(labels), "properties": dict(properties)}


def _workspace_command(
    owner_id: str,
    history: Sequence[tuple[Asset, str]],
    prior: tuple[str, WriteReceipt] | None,
    key: str,
    command: Callable[[InMemoryGraphWriteService], WriteReceipt],
) -> tuple[WriteReceipt, tuple[Asset, ...], Any | None]:
    """Localize the deliberate bridge into the in-memory command engine.

    Its private maps are only a transaction-local workspace: Postgres remains
    the source of truth and every accepted delta is appended before return.
    """
    engine = InMemoryGraphWriteService(owner_id)
    for asset, _ in history:
        if asset.id in engine._nodes:
            raise GraphWriteError("persisted Asset identity is duplicated")
        engine._nodes[asset.id] = asset
        engine._node_history[asset.id] = [asset]
    if prior is not None:
        engine._idempotency[key] = (prior[0], prior[1])
    before = set(engine._nodes)
    audit_count = len(engine._audit)
    receipt = command(engine)
    if receipt.replayed:
        return receipt, (), None
    added = tuple(node for identity, node in engine._nodes.items() if identity not in before)
    new_audits = engine._audit[audit_count:]
    if len(added) != 1 or not isinstance(added[0], Asset) or added[0].node_type is not NodeType.ASSET or len(new_audits) != 1:
        raise GraphWriteError("Asset command produced an invalid append set")
    return receipt, (added[0],), new_audits[0]


class PostgresAssetWriteService:
    """Append Asset records through the caller's owner-scoped Postgres transaction.

    The caller must authenticate and establish the matching owner/RLS context
    before the first record read, use READ COMMITTED (never a REPEATABLE READ
    reader snapshot), and provide a transaction with runtime read/insert grants.
    The advisory transaction lock is this adapter's first SQL statement. Methods
    neither open connections nor commit the caller's transaction.
    """

    def __init__(self, cursor: Any, owner_id: str) -> None:
        if not callable(getattr(cursor, "execute", None)) or not callable(getattr(cursor, "fetchall", None)):
            raise TypeError("a DB-API cursor is required")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id is required")
        self._cursor = cursor
        self.owner_id = owner_id.strip()
        self._savepoint = 0

    def get_node(self, node_id: str) -> Asset | None:
        if not isinstance(node_id, str) or not node_id.strip():
            raise GraphWriteError("node_id must be a non-empty string")
        self._cursor.execute(_SELECT_ASSETS, (self.owner_id,))
        values = [_asset_from_record(_field(row, 0, "element_id"), _field(row, 1, "record"), owner_id=self.owner_id)
                  for row in self._cursor.fetchall()]
        return next((asset for asset, _ in values if asset.id == node_id.strip()), None)

    def put_node(
        self,
        node: Any,
        *,
        idempotency_key: str,
        expected_revision: int | None = None,
        operation: str = "put_node",
        actor: str = "local-owner",
    ) -> WriteReceipt:
        if not isinstance(node, Asset) or node.node_type is not NodeType.ASSET or operation not in {"put_node", "capture_asset"}:
            raise GraphWriteError("Postgres Asset writer only accepts Asset put_node/capture_asset")
        return self._write(idempotency_key, lambda engine: engine.put_node(
            node, idempotency_key=idempotency_key, expected_revision=expected_revision,
            operation=operation, actor=actor,
        ))

    def capture_asset(self, node: Asset, *, idempotency_key: str, actor: str = "local-owner") -> WriteReceipt:
        return self.put_node(node, idempotency_key=idempotency_key, operation="capture_asset", actor=actor)

    def revise_asset(
        self, *, asset_id: str, name: str, description: str, expected_revision: int,
        idempotency_key: str, kind: Any = None, home_category: Any = None, actor: str = "local-owner",
    ) -> WriteReceipt:
        return self._write(idempotency_key, lambda engine: engine.revise_asset(
            asset_id=asset_id, name=name, description=description, expected_revision=expected_revision,
            idempotency_key=idempotency_key, kind=kind, home_category=home_category, actor=actor,
        ))

    def archive_asset(self, asset_id: str, *, expected_revision: int, idempotency_key: str,
                      actor: str = "local-owner") -> WriteReceipt:
        return self._write(idempotency_key, lambda engine: engine.archive_asset(
            asset_id, expected_revision=expected_revision, idempotency_key=idempotency_key, actor=actor,
        ))

    def restore_asset(self, asset_id: str, *, expected_revision: int, idempotency_key: str,
                      actor: str = "local-owner") -> WriteReceipt:
        return self._write(idempotency_key, lambda engine: engine.restore_asset(
            asset_id, expected_revision=expected_revision, idempotency_key=idempotency_key, actor=actor,
        ))

    def _write(self, key: str, command: Callable[[InMemoryGraphWriteService], WriteReceipt]) -> WriteReceipt:
        self._savepoint += 1
        savepoint = f"nebula_asset_write_{self._savepoint}"
        try:
            self._cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("nebula-write:" + self.owner_id,))
        except Exception:
            raise GraphWriteError("Asset transaction lock could not be acquired") from None
        try:
            self._cursor.execute(_SELECT_ISOLATION)
            isolation_rows = self._cursor.fetchall()
            if len(isolation_rows) != 1 or str(_field(isolation_rows[0], 0, "current_setting")).lower() != "read committed":
                raise GraphWriteError("Asset writes require READ COMMITTED isolation")
        except GraphWriteError:
            raise
        except Exception:
            raise GraphWriteError("Asset transaction isolation could not be verified") from None
        try:
            self._cursor.execute(f"SAVEPOINT {savepoint}")
        except Exception:
            raise GraphWriteError("Asset transaction savepoint could not be created") from None
        try:
            self._cursor.execute(_SELECT_RECEIPT, (self.owner_id, key))
            receipt_rows = self._cursor.fetchall()
            if len(receipt_rows) > 1:
                raise GraphWriteError("persisted Asset receipt is ambiguous")
            runtime_prior = None
            if receipt_rows:
                row = receipt_rows[0]
                operation, fingerprint = _field(row, 0, "operation"), _field(row, 1, "fingerprint")
                persisted_receipt = _decode_receipt(_field(row, 2, "receipt"), key=key)
                if persisted_receipt.operation != operation or not isinstance(fingerprint, str) or len(fingerprint) != 64:
                    raise GraphWriteError("persisted Asset receipt is invalid")
                runtime_prior = (fingerprint, persisted_receipt)

            self._cursor.execute(_SELECT_AUDIT, (self.owner_id, key))
            audit_rows = self._cursor.fetchall()
            if len(audit_rows) > 1:
                raise GraphWriteError("persisted Asset audit is ambiguous")
            imported_prior = None
            if audit_rows:
                imported_prior = _audit_receipt(_field(audit_rows[0], 1, "record"), owner_id=self.owner_id, key=key)
            if runtime_prior and imported_prior:
                if (runtime_prior[0], _receipt_json(runtime_prior[1])) != (imported_prior[0], _receipt_json(imported_prior[1])):
                    raise GraphWriteError("runtime receipt and audit do not agree")
            prior = runtime_prior or imported_prior

            history: list[tuple[Asset, str]] = []
            if prior is None:
                self._cursor.execute(_SELECT_ASSETS, (self.owner_id,))
                history = [
                    _asset_from_record(_field(row, 0, "element_id"), _field(row, 1, "record"), owner_id=self.owner_id)
                    for row in self._cursor.fetchall()
                ]
            receipt, added, audit = _workspace_command(self.owner_id, history, prior, key, command)
            if receipt.replayed:
                self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
                return receipt
            if audit is None or len(added) != 1:
                raise GraphWriteError("Asset command produced an invalid append set")
            new_asset = added[0]
            audit_id = "audit_" + sha256(f"{self.owner_id}:{key}".encode("utf-8")).hexdigest()[:32]
            new_ids = [new_asset.id, audit_id]
            self._cursor.execute(_SELECT_ID_COLLISIONS, (self.owner_id, new_ids))
            if self._cursor.fetchall():
                raise NodeAlreadyExistsError("Asset or audit id is already registered")

            element_by_id = {asset.id: element_id for asset, element_id in history}
            appended_records = []
            appended_relationships = []
            for asset in added:
                element_id = _runtime_element_id("node", self.owner_id, asset.id)
                element_by_id[asset.id] = element_id
                appended_records.append(_node_record(element_id, ("Asset",), node_properties(asset)))
            for asset in added:
                if asset.supersedes_id is None:
                    continue
                predecessor = element_by_id.get(asset.supersedes_id)
                if predecessor is None:
                    raise GraphWriteError("Asset predecessor is missing from owner history")
                relation_id = _runtime_element_id("relationship", self.owner_id, f"SUPERSEDES:{asset.id}:{asset.supersedes_id}")
                appended_relationships.append({
                    "element_id": relation_id, "record_type": "relationship", "type": "SUPERSEDES",
                    "start_node_element_id": element_by_id[asset.id], "end_node_element_id": predecessor,
                    "properties": {"id": relation_id, "owner_id": self.owner_id},
                })
            audit_properties = {
                "id": audit_id, "owner_id": self.owner_id, "actor": audit.actor,
                "operation": receipt.operation, "target_id": receipt.target_id,
                "target_type": receipt.target_type, "revision": receipt.revision,
                "idempotency_key": key, "payload_fingerprint": audit.payload_fingerprint,
            }
            audit_element_id = _runtime_element_id("node", self.owner_id, audit_id)
            appended_records.append(_node_record(audit_element_id, ("FounderGraphAudit",), audit_properties))
            node_element_ids = [record["element_id"] for record in appended_records]
            self._cursor.execute(_SELECT_NODE_ELEMENT_COLLISIONS, (node_element_ids,))
            if self._cursor.fetchall():
                raise NodeAlreadyExistsError("Asset node element id is already registered")
            if appended_relationships:
                relationship_ids = [record["element_id"] for record in appended_relationships]
                self._cursor.execute(_SELECT_RELATIONSHIP_COLLISIONS, (relationship_ids, self.owner_id, relationship_ids))
                if self._cursor.fetchall():
                    raise NodeAlreadyExistsError("Asset relationship element id is already registered")
            for record in appended_records:
                self._cursor.execute(_INSERT_NODE, (record["element_id"], json.dumps(record, sort_keys=True, separators=(",", ":"))))
            for relation in appended_relationships:
                self._cursor.execute(_INSERT_RELATIONSHIP, (
                    relation["element_id"], json.dumps(relation, sort_keys=True, separators=(",", ":")),
                ))
            receipt_value = _receipt_json(receipt)
            self._cursor.execute(_INSERT_RECEIPT, (
                self.owner_id, key, receipt.operation, audit.payload_fingerprint,
                json.dumps(receipt_value, sort_keys=True, separators=(",", ":")),
            ))
            self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
            return receipt
        except GraphWriteError:
            self._rollback_savepoint(savepoint)
            raise
        except Exception as error:
            self._rollback_savepoint(savepoint)
            raise GraphWriteError("Asset write could not be completed") from error

    def _rollback_savepoint(self, savepoint: str) -> None:
        try:
            self._cursor.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
        except Exception:
            raise GraphWriteError("Asset transaction could not be safely rolled back") from None
