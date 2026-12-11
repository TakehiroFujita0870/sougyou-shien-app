"""Append-only Postgres persistence for the canonical save_idea_brief command."""
from __future__ import annotations

from dataclasses import replace
from collections.abc import Mapping, Sequence
from typing import Any

from .founder_graph import Idea
from .founder_graph_job_store import FounderGraphJobStore, _stored_time
from .founder_graph_neo4j import Neo4jGraphGateway
from .founder_graph_neo4j_idea_brief import _decode_persisted_idea_brief, _serialize_persisted_idea_brief
from .founder_graph_postgres_asset_write import (
    _SELECT_AUDIT,
    _SELECT_ID_COLLISIONS,
    _SELECT_RECEIPT,
    _audit_receipt,
    _decode_receipt,
    _receipt_json,
)
from .founder_graph_postgres_brief_read import _BRIEF_HISTORY, _MAX_BRIEF_HISTORY
from .founder_graph_postgres_idea_workspace import PostgresIdeaCommandWorkspace
from .founder_graph_postgres_read import _CITATIONS, _valid_citation
from .founder_graph_postgres_write_common import append_runtime_delta, runtime_node_record
from .founder_graph_write import (
    GraphWriteError,
    IdempotencyConflictError,
    InMemoryGraphWriteService,
    RevisionConflictError,
    WriteReceipt,
    payload_fingerprint,
)
from .idea_brief import IdeaBriefVersion
from .source_citations import researched_evidence_ids


_BRIEF_BY_ID = """SELECT p->>'id' AS id,p->>'owner_id' AS owner_id,p->>'node_type' AS node_type,
CASE WHEN p->>'revision' ~ '^[0-9]{1,9}$' THEN (p->>'revision')::integer END AS revision,
p->>'idea_lineage_root_id' AS idea_lineage_root_id,p->>'supersedes_id' AS supersedes_id,
p->>'payload_json' AS payload_json
FROM nebula_graph.read_nodes n CROSS JOIN LATERAL (SELECT n.record->'properties' p) x
WHERE p->>'owner_id'=%s AND p->>'id'=%s AND (n.record->'labels') ? 'IdeaBriefVersion'
ORDER BY n.element_id LIMIT 2"""

_SUPERSEDE_JOBS = """INSERT INTO nebula_graph.aggregate_snapshots(element_id,snapshot_sequence,record)
SELECT n.element_id,COALESCE(s.last_sequence,0)+1,
       n.record || jsonb_build_object('properties',n.record->'properties' || jsonb_build_object(
         'state','superseded','lease_owner',NULL,'lease_token',NULL,'lease_expires_at',NULL,
         'updated_at',%s::text))
FROM nebula_graph.read_nodes n
LEFT JOIN LATERAL (SELECT max(snapshot_sequence) AS last_sequence
  FROM nebula_graph.aggregate_snapshots WHERE element_id=n.element_id) s ON true
WHERE n.record->'properties'->>'owner_id'=%s
  AND (n.record->'labels') ? 'FounderGraphJob'
  AND n.record->'properties'->>'idea_lineage_root_id'=%s
  AND n.record->'properties'->>'brief_id'<>%s
  AND n.record->'properties'->>'state' IN ('pending','leased')"""


def _row_value(row: Any, index: int, name: str) -> Any:
    return row.get(name) if isinstance(row, Mapping) else row[index]


def _rows_as_mappings(cursor: Any, rows: Sequence[Any]) -> tuple[Mapping[str, Any], ...]:
    result: list[Mapping[str, Any]] = []
    for row in rows:
        if isinstance(row, Mapping):
            result.append(row)
            continue
        description = getattr(cursor, "description", None)
        if not isinstance(description, (tuple, list)) or len(description) != len(row):
            raise GraphWriteError("Postgres row shape is invalid")
        result.append({column[0]: value for column, value in zip(description, row)})
    return tuple(result)


def _brief_from_row(row: Mapping[str, Any], *, owner_id: str) -> IdeaBriefVersion:
    try:
        return _decode_persisted_idea_brief({
            "id": row.get("id"),
            "owner_id": row.get("owner_id"),
            "node_type": row.get("node_type"),
            "revision": row.get("revision"),
            "idea_lineage_root_id": row.get("idea_lineage_root_id"),
            "supersedes_id": row.get("supersedes_id"),
            "payload_json": row.get("payload_json"),
        }, owner_id=owner_id, legacy_label_checked=True)
    except Exception:
        raise GraphWriteError("persisted IdeaBrief record is invalid") from None


def _job_record(brief: IdeaBriefVersion) -> dict[str, Any]:
    owner_id = brief.owner_id
    job_id = FounderGraphJobStore.job_id_for(owner_id, brief.id)
    instant = _stored_time(brief.created_at)
    # Match FounderGraphJobStore.enqueue_tx exactly; the label is the type.
    properties = {
        "id": job_id,
        "owner_id": owner_id,
        "brief_id": brief.id,
        "idea_lineage_root_id": brief.idea_lineage_root_id,
        "based_on_idea_id": brief.based_on_idea_id,
        "state": "pending",
        "attempt_count": 0,
        "max_attempts": 5,
        "available_at": instant,
        "lease_owner": None,
        "lease_token": None,
        "lease_expires_at": None,
        "last_transition": None,
        "last_lease_token": None,
        "candidate_manifest_json": None,
        "candidate_payloads_json": None,
        "last_error_code": None,
        "created_at": instant,
        "updated_at": instant,
    }
    return runtime_node_record(owner_id, job_id, ("FounderGraphJob",), properties)


class PostgresIdeaBriefWriteService:
    """Owner-bound adapter using InMemoryGraphWriteService as a command validator.

    The caller supplies one READ COMMITTED transaction and owns its commit or
    rollback. This adapter takes the shared owner lock before record reads,
    appends the Brief/job/audit/receipt atomically, and never mutates archive
    rows or commits the caller's transaction.
    """

    def __init__(self, cursor: Any, owner_id: str) -> None:
        if not callable(getattr(cursor, "execute", None)) or not callable(getattr(cursor, "fetchall", None)):
            raise TypeError("a DB-API cursor is required")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("owner_id is required")
        self._cursor = cursor
        self.owner_id = owner_id.strip()
        self.workspace = PostgresIdeaCommandWorkspace(cursor, self.owner_id)
        self._savepoint = 0

    def get_write_receipt(self, idempotency_key: str, *, operation: str | None = None) -> WriteReceipt | None:
        prior = self._prior_receipt(idempotency_key)
        if prior is None:
            return None
        if operation is not None and prior[1].operation != operation:
            raise IdempotencyConflictError("idempotency key was recorded for a different operation")
        return replace(prior[1], replayed=True)

    def get_node(self, node_id: str) -> Any | None:
        return self.workspace.get_node(node_id)

    def get(self, brief_id: str) -> IdeaBriefVersion | None:
        self.workspace.ensure_write_transaction()
        if not isinstance(brief_id, str) or not brief_id.strip() or len(brief_id) > 200:
            raise GraphWriteError("Brief id is invalid")
        self._cursor.execute(_BRIEF_BY_ID, (self.owner_id, brief_id.strip()))
        rows = self._cursor.fetchall()
        if len(rows) > 1:
            raise GraphWriteError("owner Brief identity is ambiguous")
        if not rows:
            return None
        return _brief_from_row(_rows_as_mappings(self._cursor, rows)[0], owner_id=self.owner_id)

    def latest(self, root_id: str) -> IdeaBriefVersion | None:
        history = self._read_history(root_id)
        return history[-1] if history else None

    def get_idea_brief(self, brief_id: str) -> IdeaBriefVersion | None:
        return self.get(brief_id)

    def get_latest_idea_brief(self, root_id: str) -> IdeaBriefVersion | None:
        return self.latest(root_id)

    def save_idea_brief(
        self,
        brief: IdeaBriefVersion,
        *,
        expected_latest_revision: int | None,
        idempotency_key: str,
        actor: str = "local-owner",
    ) -> WriteReceipt:
        return self.save(
            brief,
            expected_latest_revision=expected_latest_revision,
            idempotency_key=idempotency_key,
            actor=actor,
        )

    def save(
        self,
        brief: IdeaBriefVersion,
        *,
        expected_latest_revision: int | None,
        idempotency_key: str,
        actor: str = "local-owner",
    ) -> WriteReceipt:
        if not isinstance(brief, IdeaBriefVersion) or brief.owner_id != self.owner_id:
            raise GraphWriteError("Brief owner does not match the local owner")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise GraphWriteError("idempotency_key must be non-empty")
        if not isinstance(actor, str) or not actor.strip():
            raise GraphWriteError("actor must be non-empty")
        if expected_latest_revision is not None and (
            type(expected_latest_revision) is not int or expected_latest_revision < 1
        ):
            raise RevisionConflictError("expected latest brief revision must be positive or None")
        if brief.research_run_ids:
            raise GraphWriteError("this Brief port does not accept ResearchCampaign Run references")
        self.workspace.ensure_write_transaction()
        key = idempotency_key.strip()
        fingerprint = payload_fingerprint(
            "save_idea_brief", brief, brief.created_at, expected_latest_revision, self.owner_id,
        )
        prior = self._prior_receipt(key)
        if prior is not None:
            old_fingerprint, old_receipt = prior
            if (
                old_fingerprint != fingerprint
                or old_receipt.operation != "save_idea_brief"
                or old_receipt.target_id != brief.id
                or old_receipt.target_type != "idea_brief_version"
                or old_receipt.revision != brief.revision
            ):
                raise IdempotencyConflictError("idempotency key was reused with a different payload")
            return replace(old_receipt, replayed=True)

        self._savepoint += 1
        savepoint = f"nebula_brief_write_{self._savepoint}"
        try:
            self._cursor.execute(f"SAVEPOINT {savepoint}")
        except Exception:
            raise GraphWriteError("Brief transaction savepoint could not be created") from None
        try:
            lineage = self.workspace.load_idea_lineage(brief.idea_lineage_root_id)
            if not lineage or not any(isinstance(node, Idea) and node.id == brief.idea_lineage_root_id for node in lineage):
                raise GraphWriteError("Brief Idea lineage root is missing")
            history = self._read_history(brief.idea_lineage_root_id)
            if brief.origin == "prior_research_import":
                self._validate_prior_research_citations(brief)
                evidence_ids = researched_evidence_ids(brief.sections)
                self.workspace.load_evidence_lineages(evidence_ids)

            engine = InMemoryGraphWriteService(self.owner_id)
            self.workspace.seed_engine(engine, idea_briefs=history)
            before_audits = len(engine.audit_events())
            receipt = engine.save_idea_brief(
                brief,
                expected_latest_revision=expected_latest_revision,
                idempotency_key=key,
                actor=actor,
            )
            new_audits = engine.audit_events()[before_audits:]
            if receipt.replayed or len(new_audits) != 1:
                raise GraphWriteError("Brief command produced an invalid append set")
            audit = new_audits[0]
            node = runtime_node_record(
                self.owner_id, brief.id, ("IdeaBriefVersion",), _serialize_persisted_idea_brief(brief),
            )
            append_runtime_delta(
                self._cursor,
                self.owner_id,
                nodes=(node, _job_record(brief)),
                relationships=(),
                receipt=receipt,
                audit=audit,
            )
            self._cursor.execute(_SUPERSEDE_JOBS, (
                _stored_time(brief.created_at),
                self.owner_id,
                brief.idea_lineage_root_id,
                brief.id,
            ))
            self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
            return receipt
        except GraphWriteError:
            self._rollback_savepoint(savepoint)
            raise
        except Exception:
            self._rollback_savepoint(savepoint)
            raise GraphWriteError("Brief write could not be completed") from None

    def _rollback_savepoint(self, savepoint: str) -> None:
        try:
            self._cursor.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            self._cursor.execute(f"RELEASE SAVEPOINT {savepoint}")
        except Exception:
            raise GraphWriteError("Brief transaction could not be safely rolled back") from None

    def _read_history(self, root_id: str) -> tuple[IdeaBriefVersion, ...]:
        self.workspace.ensure_write_transaction()
        if not isinstance(root_id, str) or not root_id.strip() or len(root_id) > 200:
            raise GraphWriteError("Brief lineage root is invalid")
        self._cursor.execute(_BRIEF_HISTORY, {
            "owner_id": self.owner_id,
            "root_id": root_id.strip(),
            "row_limit": _MAX_BRIEF_HISTORY + 1,
        })
        rows = self._cursor.fetchall()
        if len(rows) > _MAX_BRIEF_HISTORY:
            raise GraphWriteError("Brief lineage exceeds its read bound")
        mapped = _rows_as_mappings(self._cursor, rows)
        try:
            history = tuple(_brief_from_row(row, owner_id=self.owner_id) for row in mapped)
            if len({brief.id for brief in history}) != len(history):
                raise ValueError("duplicate Brief identities")
            if history:
                Neo4jGraphGateway._validate_idea_brief_chain(history, root_id.strip())
        except GraphWriteError:
            raise
        except Exception:
            raise GraphWriteError("persisted Brief lineage is invalid") from None
        return history

    def _validate_prior_research_citations(self, brief: IdeaBriefVersion) -> None:
        evidence_ids = researched_evidence_ids(brief.sections)
        if not evidence_ids:
            raise GraphWriteError("prior-research Brief requires Evidence citations")
        self._cursor.execute(_CITATIONS, {"owner_id": self.owner_id, "evidence_ids": list(evidence_ids)})
        rows = _rows_as_mappings(self._cursor, self._cursor.fetchall())
        if len(rows) != len(evidence_ids):
            raise GraphWriteError("prior-research Brief Evidence must be current and shareable")
        found: set[str] = set()
        for row in rows:
            evidence_id = row.get("evidence_id")
            if (
                not isinstance(evidence_id, str)
                or evidence_id in found
                or _valid_citation(row, self.owner_id) is None
            ):
                raise GraphWriteError("prior-research Brief Evidence must be current and shareable")
            found.add(evidence_id)
        if found != set(evidence_ids):
            raise GraphWriteError("prior-research Brief Evidence must be current and shareable")

    def _prior_receipt(self, key: str) -> tuple[str, WriteReceipt] | None:
        if not isinstance(key, str) or not key.strip() or len(key) > 200:
            raise GraphWriteError("idempotency_key is invalid")
        self.workspace.ensure_write_transaction()
        normalized = key.strip()
        self._cursor.execute(_SELECT_RECEIPT, (self.owner_id, normalized))
        receipt_rows = self._cursor.fetchall()
        if len(receipt_rows) > 1:
            raise GraphWriteError("persisted Brief receipt is ambiguous")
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
                raise GraphWriteError("persisted Brief receipt is invalid")
            runtime = (fingerprint, receipt)

        self._cursor.execute(_SELECT_AUDIT, (self.owner_id, normalized))
        audit_rows = self._cursor.fetchall()
        if len(audit_rows) > 1:
            raise GraphWriteError("persisted Brief audit is ambiguous")
        imported: tuple[str, WriteReceipt] | None = None
        if audit_rows:
            imported = _audit_receipt(_row_value(audit_rows[0], 1, "record"), owner_id=self.owner_id, key=normalized)
        if runtime and imported and (
            runtime[0] != imported[0]
            or _receipt_json(runtime[1]) != _receipt_json(imported[1])
        ):
            raise GraphWriteError("persisted Brief receipt and audit do not agree")
        return runtime or imported


class PostgresIdeaBriefStore:
    """BriefStore facade marking that its pending candidate job is durable."""

    def __init__(self, writes: PostgresIdeaBriefWriteService) -> None:
        self.writes = writes
        self.owner_id = writes.owner_id
        # MCP only tests this marker for a durable enqueue; it is not a DB gateway.
        self.gateway = _DURABLE_QUEUE_MARKER

    def get(self, brief_id: str) -> IdeaBriefVersion | None:
        return self.writes.get(brief_id)

    def latest(self, root_id: str) -> IdeaBriefVersion | None:
        return self.writes.latest(root_id)

    def save(
        self,
        brief: IdeaBriefVersion,
        *,
        expected_latest_revision: int | None,
        idempotency_key: str,
        actor: str = "local-owner",
    ) -> WriteReceipt:
        return self.writes.save(
            brief,
            expected_latest_revision=expected_latest_revision,
            idempotency_key=idempotency_key,
            actor=actor,
        )


__all__ = ["PostgresIdeaBriefStore", "PostgresIdeaBriefWriteService"]


_DURABLE_QUEUE_MARKER = object()
