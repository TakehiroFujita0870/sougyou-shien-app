"""Postgres composition for the existing graph cleanup command boundary."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
from typing import Any

from .founder_graph import Source, Status
from .founder_graph_neo4j_codec import node_properties
from .founder_graph_source_decode import _EMBEDDING_PROPERTY_KINDS
from .founder_graph_postgres_asset_write import _INSERT_NODE
from .founder_graph_postgres_brief_write import PostgresIdeaBriefWriteService
from .founder_graph_postgres_idea_workspace import PostgresIdeaCommandWorkspace, _record_from_row, _row_mapping
from .founder_graph_postgres_idea_write import PostgresIdeaWriteService
from .founder_graph_postgres_asset_write import PostgresAssetWriteService
from .founder_graph_postgres_relation_write import PostgresRelationWriteService
from .founder_graph_postgres_write_common import append_runtime_delta, runtime_node_record
from .founder_graph_write import GraphWriteError, InMemoryGraphWriteService
from .graph_admin_cleanup import retirement_impact, synthetic_lineage


_JOURNAL = """SELECT record::text AS record FROM nebula_graph.read_nodes
WHERE record->'properties'->>'owner_id'=%s
  AND (record->'labels') ? 'FounderGraphCleanupAudit'
  AND record->'properties'->>'key'=%s
ORDER BY COALESCE((record->'properties'->>'journal_sequence')::bigint,0) DESC
LIMIT 2"""
_SOURCE = """SELECT element_id,record::text AS record FROM nebula_graph.read_nodes
WHERE record->'properties'->>'owner_id'=%s AND record->'properties'->>'id'=%s
ORDER BY element_id LIMIT 2"""
_NEXT = """SELECT COALESCE(MAX(snapshot_sequence),0)+1
FROM nebula_graph.aggregate_snapshots WHERE element_id=%s"""
_APPEND_SNAPSHOT = """INSERT INTO nebula_graph.aggregate_snapshots
(element_id,snapshot_sequence,record) VALUES(%s,%s,%s::jsonb)"""


class PostgresGraphAdminWritePort:
    """Reuse lifecycle/relation commands; keep cleanup receipts durable."""

    def __init__(self, cursor: Any, *, owner_id: str, reader: Any) -> None:
        self.owner_id = owner_id
        if getattr(reader, "owner_id", None) != owner_id:
            raise ValueError("admin reader owner differs")
        if getattr(reader, "transaction_cursor", None) is not cursor:
            raise ValueError("admin reader must use the same transaction cursor")
        if not callable(getattr(reader, "invalidate", None)):
            raise ValueError("admin reader must support snapshot invalidation")
        self._cursor, self.reader = cursor, reader
        self.workspace = PostgresIdeaCommandWorkspace(cursor, owner_id)
        self.workspace.ensure_write_transaction()
        # Discard any inventory loaded before this transaction acquired the
        # owner lock. All impact checks now read the same protected RC cursor.
        reader.invalidate()
        self._relations = PostgresRelationWriteService(cursor, owner_id)
        self._ideas = PostgresIdeaWriteService(cursor, owner_id)
        self._assets = PostgresAssetWriteService(cursor, owner_id)

    def read_admin_inventory(self):
        return self.reader.inventory()

    def read_admin_legacy_relations(self):
        return self.reader.legacy_relations()

    def _invalidate(self):
        invalidate = getattr(self.reader, "invalidate", None)
        if callable(invalidate):
            invalidate()
        # Another operation in this cleanup request must see newly appended
        # revisions, rather than a preceding command workspace's cached nodes.
        self.workspace = PostgresIdeaCommandWorkspace(self._cursor, self.owner_id)
        self._relations = PostgresRelationWriteService(self._cursor, self.owner_id)
        self._ideas = PostgresIdeaWriteService(self._cursor, self.owner_id)
        self._assets = PostgresAssetWriteService(self._cursor, self.owner_id)

    @contextmanager
    def cleanup_transaction(self):
        self.workspace.ensure_write_transaction()
        yield

    def get_write_receipt(self, key):
        return PostgresIdeaBriefWriteService(self._cursor, self.owner_id).get_write_receipt(key)

    def get_node(self, identity):
        return self._relations.get_node(identity)

    def get_latest_idea_brief(self, root):
        return self._relations.get_latest_idea_brief(root)

    def get_current_idea_id(self, root):
        return self._relations.get_current_idea_id(root)

    def get_relation_assertion_family(self, family):
        return self._relations.get_relation_assertion_family(family)

    def save_relation_assertion(self, *args, **kwargs):
        receipt = self._relations.save_relation_assertion(*args, **kwargs)
        self._invalidate()
        return receipt

    def _lifecycle(self, writer, operation, *args, **kwargs):
        receipt = getattr(writer, operation)(*args, **kwargs)
        self._invalidate()
        return receipt

    def archive_idea(self, *args, **kwargs):
        return self._lifecycle(self._ideas, "archive_idea", *args, **kwargs)

    def restore_idea(self, *args, **kwargs):
        return self._lifecycle(self._ideas, "restore_idea", *args, **kwargs)

    def archive_asset(self, *args, **kwargs):
        return self._lifecycle(self._assets, "archive_asset", *args, **kwargs)

    def restore_asset(self, *args, **kwargs):
        return self._lifecycle(self._assets, "restore_asset", *args, **kwargs)

    def write_cleanup_journal(self, key, fingerprint, result=None):
        """Append journal states to the existing backed-up runtime area."""
        if not isinstance(key, str) or not 1 <= len(key) <= 200:
            raise GraphWriteError("cleanup journal key is invalid")
        if not isinstance(fingerprint, str) or len(fingerprint) != 64 or any(c not in "0123456789abcdef" for c in fingerprint):
            raise GraphWriteError("cleanup journal fingerprint is invalid")
        self.workspace.ensure_write_transaction()
        self._cursor.execute(_JOURNAL, (self.owner_id, key))
        rows = self._cursor.fetchall()
        old, sequence = None, 0
        for index, row in enumerate(rows):
            envelope = json.loads(row[0] if not isinstance(row, dict) else row["record"])
            properties = envelope.get("properties", {})
            if properties.get("owner_id") != self.owner_id or properties.get("key") != key:
                raise GraphWriteError("cleanup journal identity differs")
            if properties.get("fingerprint") != fingerprint:
                raise GraphWriteError("cleanup journal idempotency conflict")
            step = properties.get("journal_sequence", 0)
            if type(step) is not int or step < 0 or index and step >= sequence:
                raise GraphWriteError("cleanup journal history is ambiguous")
            if index == 0:
                sequence = step
                old = properties.get("result")
                if isinstance(old, str):
                    old = json.loads(old)
                if not isinstance(old, dict):
                    raise GraphWriteError("cleanup journal result is invalid")
        if result is not None:
            if not isinstance(result, dict):
                raise GraphWriteError("cleanup journal result is invalid")
            serialized = json.dumps(result, sort_keys=True, ensure_ascii=False, allow_nan=False)
            if len(serialized.encode("utf-8")) > 256 * 1024:
                raise GraphWriteError("cleanup journal result exceeds its bound")
            identity = "cleanup-audit_" + sha256(f"{self.owner_id}:{key}:{sequence+1}".encode()).hexdigest()
            record = runtime_node_record(self.owner_id, identity, ("FounderGraphCleanupAudit",), {
                "id": identity, "owner_id": self.owner_id, "key": key,
                "fingerprint": fingerprint, "journal_sequence": sequence + 1, "result": serialized,
            })
            self._cursor.execute(_INSERT_NODE, (record["element_id"], json.dumps(record, ensure_ascii=False)))
        return deepcopy(old)

    def put_node(self, source, *, expected_revision, idempotency_key, operation, actor):
        """Only canonical synthetic Source archive/restore can mutate snapshots."""
        if not isinstance(source, Source) or source.owner_id != self.owner_id or operation not in {"archive_synthetic", "restore_synthetic"}:
            raise GraphWriteError("unsupported admin node mutation")
        self.workspace.ensure_write_transaction()
        self._cursor.execute("SAVEPOINT nebula_cleanup_source")
        try:
            prior = self._relations._prior_receipt(idempotency_key)
            engine = InMemoryGraphWriteService(self.owner_id)
            if prior is not None:
                engine._idempotency[idempotency_key] = prior
            else:
                current = self.workspace.get_node(source.id)
                target_status = Status.ARCHIVED if operation == "archive_synthetic" else Status.ACTIVE
                before_status = Status.ACTIVE if operation == "archive_synthetic" else Status.ARCHIVED
                if (not isinstance(current, Source) or current.status != before_status
                    or source.status != target_status
                    or replace(current, status=source.status, revision=source.revision) != source):
                    raise GraphWriteError("Source cleanup changes unexpected fields")
                payloads, edges = self.reader.inventory()
                if not synthetic_lineage(payloads, source.id):
                    raise GraphWriteError("Source synthetic lineage is unverified")
                if operation == "archive_synthetic":
                    retirement_impact(payloads, edges, source.id)
                revisions = [identity for identity, payload in payloads.items()
                    if payload.get("node_type") == "source_revision" and payload.get("source_id") == source.id]
                if len(revisions) > 500:
                    raise GraphWriteError("Source cleanup history exceeds its bound")
                for identity in revisions:
                    self.workspace.get_node(identity)
                self.workspace.seed_engine(engine)
            receipt = engine.put_node(source, expected_revision=expected_revision,
                idempotency_key=idempotency_key, operation=operation, actor=actor)
            if not receipt.replayed:
                self._cursor.execute(_SOURCE, (self.owner_id, source.id))
                rows = [_row_mapping(self._cursor, row) for row in self._cursor.fetchall()]
                if len(rows) != 1:
                    raise GraphWriteError("Source cleanup identity is ambiguous")
                element_id, record, _properties = _record_from_row(rows[0])
                record["properties"].update(node_properties(source))
                # Status is part of the canonical search projection. Its old
                # local-model vector/hash cannot describe this new snapshot.
                # Keep the original row/history; the cloud index is derived
                # independently and its trigger queues this new state.
                for name in _EMBEDDING_PROPERTY_KINDS:
                    record["properties"].pop(name, None)
                self._cursor.execute(_NEXT, (element_id,))
                sequence_rows = self._cursor.fetchall()
                if len(sequence_rows) != 1 or type(sequence_rows[0][0]) is not int:
                    raise GraphWriteError("Source cleanup sequence is unavailable")
                self._cursor.execute(_APPEND_SNAPSHOT, (element_id, sequence_rows[0][0], json.dumps(record, ensure_ascii=False)))
                audits = engine.audit_events()
                if len(audits) != 1:
                    raise GraphWriteError("Source cleanup audit is unavailable")
                append_runtime_delta(self._cursor, self.owner_id, nodes=(), relationships=(), receipt=receipt, audit=audits[0])
            self._cursor.execute("RELEASE SAVEPOINT nebula_cleanup_source")
            self._invalidate()
            return receipt
        except BaseException:
            self._cursor.execute("ROLLBACK TO SAVEPOINT nebula_cleanup_source")
            self._cursor.execute("RELEASE SAVEPOINT nebula_cleanup_source")
            raise
