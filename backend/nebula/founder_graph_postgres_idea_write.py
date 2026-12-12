"""Append-only Postgres persistence for canonical Idea edit and lifecycle commands."""
from __future__ import annotations

from dataclasses import replace
import json
from collections.abc import Mapping
from typing import Any, Callable

from .founder_graph import Idea, NodeType
from .founder_graph_idea_revision import (
    IdeaRevisionCommand,
    build_idea_revision_successor,
    prepare_idea_revision,
    prepare_idea_status_transition,
)
from .founder_graph_postgres_asset_write import (
    _SELECT_AUDIT,
    _SELECT_RECEIPT,
    _audit_receipt,
    _decode_receipt,
    _receipt_json,
    _runtime_element_id,
)
from .founder_graph_postgres_idea_workspace import PostgresIdeaCommandWorkspace
from .founder_graph_neo4j_codec import node_properties
from .founder_graph_postgres_write_common import append_runtime_delta, runtime_node_record
from .founder_graph_write import (
    AuditEvent,
    GraphWriteError,
    GraphWriteNotFoundError,
    IdempotencyConflictError,
    InMemoryGraphWriteService,
    NodeAlreadyExistsError,
    WriteReceipt,
)


_SELECT_IDEA_ELEMENT = """SELECT element_id FROM nebula_graph.read_nodes
WHERE record->'properties'->>'owner_id'=%s
  AND record->'properties'->>'node_type'='idea'
  AND record->'properties'->>'id'=%s ORDER BY element_id LIMIT 2"""


def _row_value(row: Any, index: int, name: str) -> Any:
    return row.get(name) if isinstance(row, Mapping) else row[index]


class PostgresIdeaWriteService:
    """Owner-bound Idea writer; the caller owns and commits the DB transaction."""

    def __init__(self, cursor: Any, owner_id: str) -> None:
        if not callable(getattr(cursor, "execute", None)) or not callable(getattr(cursor, "fetchall", None)):
            raise TypeError("a DB-API cursor is required")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id is required")
        self._cursor = cursor
        self.owner_id = owner_id.strip()
        self.workspace = PostgresIdeaCommandWorkspace(cursor, self.owner_id)
        self._savepoint = 0

    def get_node(self, node_id: str) -> Any | None:
        return self.workspace.get_node(node_id)

    def get_write_receipt(self, idempotency_key: str, *, operation: str | None = None) -> WriteReceipt | None:
        prior = self._prior_receipt(idempotency_key)
        if prior is None:
            return None
        if operation is not None and prior[1].operation != operation:
            raise IdempotencyConflictError("idempotency key was recorded for a different operation")
        return replace(prior[1], replayed=True)

    def revise_idea(
        self,
        *,
        idea_id: str,
        title: str,
        description: str,
        expected_revision: int,
        idempotency_key: str,
        actor: str = "local-owner",
    ) -> WriteReceipt:
        command = prepare_idea_revision(
            self.owner_id,
            idea_id=idea_id,
            title=title,
            description=description,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            actor=actor,
        )
        return self._write(
            operation="revise_idea",
            idea_id=command.idea_id,
            expected_revision=command.expected_revision,
            idempotency_key=command.idempotency_key,
            actor=command.actor,
            fingerprint=command.fingerprint,
            successor_id=command.successor_id,
            command=lambda engine: self._revise_in_workspace(engine, command),
        )

    def archive_idea(
        self,
        idea_id: str,
        *,
        expected_revision: int,
        idempotency_key: str,
        actor: str = "local-owner",
    ) -> WriteReceipt:
        return self._transition_idea_status(
            idea_id,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            actor=actor,
            operation="archive_idea",
        )

    def restore_idea(
        self,
        idea_id: str,
        *,
        expected_revision: int,
        idempotency_key: str,
        actor: str = "local-owner",
    ) -> WriteReceipt:
        return self._transition_idea_status(
            idea_id,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            actor=actor,
            operation="restore_idea",
        )

    def _transition_idea_status(
        self,
        idea_id: str,
        *,
        expected_revision: int,
        idempotency_key: str,
        actor: str,
        operation: str,
    ) -> WriteReceipt:
        (
            _,
            expected_revision,
            idea_id,
            idempotency_key,
            actor,
            _,
            fingerprint,
            successor_id,
        ) = prepare_idea_status_transition(
            self.owner_id,
            idea_id,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            actor=actor,
            operation=operation,
        )
        return self._write(
            operation=operation,
            idea_id=idea_id,
            expected_revision=expected_revision,
            idempotency_key=idempotency_key,
            actor=actor,
            fingerprint=fingerprint,
            successor_id=successor_id,
            command=lambda engine: getattr(engine, operation)(
                idea_id,
                expected_revision=expected_revision,
                idempotency_key=idempotency_key,
                actor=actor,
            ),
        )

    def _revise_in_workspace(
        self,
        engine: InMemoryGraphWriteService,
        command: IdeaRevisionCommand,
    ) -> WriteReceipt:
        supplied = engine.get_node(command.idea_id)
        if not isinstance(supplied, Idea) or supplied.owner_id != self.owner_id:
            raise GraphWriteNotFoundError("Idea does not exist for the local owner")
        current = engine._current_idea_locked(supplied)
        successor = build_idea_revision_successor(current, command)
        if successor.id in engine._nodes or successor.id in engine._idea_briefs:
            raise NodeAlreadyExistsError("Idea revision id is already registered")
        receipt = WriteReceipt(
            "revise_idea", successor.id, NodeType.IDEA.value, successor.revision,
            command.idempotency_key,
        )
        engine._nodes[successor.id] = successor
        engine._node_history[successor.id] = [successor]
        engine._append_audit(receipt, command.actor, command.fingerprint)
        engine._idempotency[command.idempotency_key] = (command.fingerprint, receipt)
        return receipt

    def _write(
        self,
        *,
        operation: str,
        idea_id: str,
        expected_revision: int,
        idempotency_key: str,
        actor: str,
        fingerprint: str,
        successor_id: str,
        command: Callable[[InMemoryGraphWriteService], WriteReceipt],
    ) -> WriteReceipt:
        # This is deliberately the first SQL operation in a write transaction.
        self.workspace.ensure_write_transaction()
        self._savepoint += 1
        savepoint = f"nebula_idea_write_{self._savepoint}"
        try:
            self._cursor.execute(f"SAVEPOINT {savepoint}")
        except Exception:
            raise GraphWriteError("Idea transaction savepoint could not be created") from None
        try:
            prior = self._prior_receipt(idempotency_key)
            if prior is not None:
                prior_fingerprint, prior_receipt = prior
                if (
                    prior_fingerprint != fingerprint
                    or prior_receipt.operation != operation
                    or prior_receipt.target_id != successor_id
                    or prior_receipt.target_type != NodeType.IDEA.value
                    or prior_receipt.revision != expected_revision + 1
                ):
                    raise IdempotencyConflictError("idempotency key was reused with a different payload")
                self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
                return replace(prior_receipt, replayed=True)

            self.workspace.load_idea_lineage(idea_id)
            engine = InMemoryGraphWriteService(self.owner_id)
            self.workspace.seed_engine(engine)
            before_ids = set(engine._nodes)
            before_audits = len(engine._audit)
            receipt = command(engine)
            added = tuple(node for identity, node in engine._nodes.items() if identity not in before_ids)
            audits = engine.audit_events()[before_audits:]
            if (
                receipt.replayed
                or receipt.operation != operation
                or receipt.target_id != successor_id
                or receipt.target_type != NodeType.IDEA.value
                or receipt.revision != expected_revision + 1
                or len(added) != 1
                or not isinstance(added[0], Idea)
                or added[0].supersedes_id is None
                or len(audits) != 1
            ):
                raise GraphWriteError("Idea command produced an invalid append set")
            successor = added[0]
            audit = audits[0]
            if (
                audit.owner_id != self.owner_id
                or audit.actor != actor
                or audit.operation != operation
                or audit.target_id != successor.id
                or audit.idempotency_key != idempotency_key
                or audit.payload_fingerprint != fingerprint
            ):
                raise GraphWriteError("Idea command audit does not match its receipt")
            predecessor = self._idea_element(successor.supersedes_id)
            successor_element = _runtime_element_id("node", self.owner_id, successor.id)
            relation_id = _runtime_element_id(
                "relationship", self.owner_id,
                f"SUPERSEDES:{successor.id}:{successor.supersedes_id}",
            )
            relationship = {
                "element_id": relation_id,
                "record_type": "relationship",
                "type": "SUPERSEDES",
                "start_node_element_id": successor_element,
                "end_node_element_id": predecessor,
                "properties": {"id": relation_id, "owner_id": self.owner_id},
            }
            node = runtime_node_record(
                self.owner_id,
                successor.id,
                ("Idea", "FounderGraphSearchable"),
                node_properties(successor),
            )
            append_runtime_delta(
                self._cursor,
                self.owner_id,
                nodes=(node,),
                relationships=(relationship,),
                receipt=receipt,
                audit=audit,
            )
            self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
            return receipt
        except GraphWriteError:
            self._rollback_savepoint(savepoint)
            raise
        except Exception:
            self._rollback_savepoint(savepoint)
            raise GraphWriteError("Idea write could not be completed") from None

    def _idea_element(self, idea_id: str) -> str:
        if not isinstance(idea_id, str) or not idea_id:
            raise GraphWriteError("Idea predecessor id is invalid")
        self._cursor.execute(_SELECT_IDEA_ELEMENT, (self.owner_id, idea_id))
        rows = self._cursor.fetchall()
        if len(rows) != 1:
            raise GraphWriteError("Idea predecessor is missing or ambiguous")
        element_id = _row_value(rows[0], 0, "element_id")
        if not isinstance(element_id, str) or not element_id:
            raise GraphWriteError("Idea predecessor element id is invalid")
        return element_id

    def _prior_receipt(self, key: str) -> tuple[str, WriteReceipt] | None:
        if not isinstance(key, str) or not key.strip() or len(key.strip()) > 256:
            raise GraphWriteError("idempotency_key is invalid")
        self.workspace.ensure_write_transaction()
        normalized = key.strip()
        self._cursor.execute(_SELECT_RECEIPT, (self.owner_id, normalized))
        receipt_rows = self._cursor.fetchall()
        if len(receipt_rows) > 1:
            raise GraphWriteError("persisted Idea receipt is ambiguous")
        runtime: tuple[str, WriteReceipt] | None = None
        if receipt_rows:
            row = receipt_rows[0]
            operation = _row_value(row, 0, "operation")
            fingerprint = _row_value(row, 1, "fingerprint")
            receipt = _decode_receipt(_row_value(row, 2, "receipt"), key=normalized)
            if (
                operation != receipt.operation
                or not isinstance(fingerprint, str)
                or len(fingerprint) != 64
                or receipt.replayed
            ):
                raise GraphWriteError("persisted Idea receipt is invalid")
            runtime = (fingerprint, receipt)

        self._cursor.execute(_SELECT_AUDIT, (self.owner_id, normalized))
        audit_rows = self._cursor.fetchall()
        if len(audit_rows) > 1:
            raise GraphWriteError("persisted Idea audit is ambiguous")
        imported: tuple[str, WriteReceipt] | None = None
        if audit_rows:
            imported = _audit_receipt(
                _row_value(audit_rows[0], 1, "record"), owner_id=self.owner_id, key=normalized,
            )
        if runtime and imported and (
            runtime[0] != imported[0]
            or _receipt_json(runtime[1]) != _receipt_json(imported[1])
        ):
            raise GraphWriteError("runtime Idea receipt and audit do not agree")
        return runtime or imported

    def _rollback_savepoint(self, savepoint: str) -> None:
        try:
            self._cursor.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
        except Exception:
            raise GraphWriteError("Idea transaction could not be safely rolled back") from None


__all__ = ["PostgresIdeaWriteService"]
