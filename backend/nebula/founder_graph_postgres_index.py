"""Owner-scoped, resumable indexing of the current shareable graph projection."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
import math
import re
from typing import Any

from .founder_graph import NodeType, SHAREABLE_PROJECTION_ALLOWLIST
from .founder_graph_mcp import McpReadSurface
from .founder_graph_postgres_search import (
    PostgresGraphSearchPort,
    _EMBEDDING_MODEL,
    _READ_NODE_ROWS,
    public_search_hash,
    public_search_text,
)
from .founder_graph_read import (
    GraphReadError,
    GraphReadNotFoundError,
    GraphReadService,
    GraphReadUnavailableError,
)


MAX_INDEX_TEXT_LENGTH = 16_000
MAX_QUEUE_CLAIM = 20
MAX_QUEUE_ATTEMPTS = 5
MAX_NODE_ID_LENGTH = 200
_LEASE_TOKEN = re.compile(r"[A-Za-z0-9_-]{16,128}\Z")
_ERROR_CODES = frozenset({"database_unavailable", "ai_unavailable", "invalid_embedding", "invalid_index_document"})
INDEXABLE_NODE_TYPES = tuple(sorted(
    node_type.value
    for node_type, fields in SHAREABLE_PROJECTION_ALLOWLIST.items()
    if fields and node_type is not NodeType.RELATION_ASSERTION
))


class GraphIndexError(RuntimeError):
    """A safe failure raised by the private Postgres index adapter."""


class GraphIndexInvalidRequest(GraphIndexError):
    """A bounded owner, key, or batch parameter is invalid."""


class GraphIndexUnavailable(GraphIndexError):
    """The index queue or its source projection could not be verified."""


@dataclass(frozen=True, slots=True)
class IndexDocument:
    owner_id: str
    element_id: str
    node_id: str
    node_type: str
    search_text: str
    document_hash: str


@dataclass(frozen=True, slots=True)
class IndexPreparation:
    document: IndexDocument | None
    unchanged: bool


@dataclass(frozen=True, slots=True)
class IndexLease:
    owner_id: str
    node_id: str
    lease_token: str
    attempts: int
    source_generation: int


@dataclass(frozen=True, slots=True)
class IndexBackfillPage:
    node_ids: tuple[str, ...]
    next_cursor: str | None


_LOCK_OWNER = "SELECT pg_advisory_xact_lock(hashtextextended(%(lock_key)s, 0))"
_TRANSACTION_ISOLATION = "SHOW transaction_isolation"
_SOURCE_GENERATION = """
SELECT generation
FROM nebula_graph.search_source_generation
WHERE owner_id=%(owner_id)s
"""
_INDEX_NODE_IDENTITY = """
SELECT n.element_id,
       n.record->'properties'->>'id' AS node_id,
       n.record->'properties'->>'owner_id' AS owner_id,
       n.record->'properties'->>'node_type' AS node_type
FROM nebula_graph.base_nodes n
WHERE n.record->'properties'->>'owner_id'=%(owner_id)s
  AND n.record->'properties'->>'id'=%(node_id)s
ORDER BY n.element_id
LIMIT 2
"""
_LOCK_SOURCE_GENERATION = """
SELECT nebula_graph.lock_search_source_generation(%(owner_id)s) AS generation
"""
_EXPIRE_EXHAUSTED = """
UPDATE nebula_graph.search_index_queue
SET status='failed', lease_token=NULL, lease_until=NULL,
    last_error_code='lease_expired', updated_at=clock_timestamp()
WHERE owner_id=%(owner_id)s AND status='leased'
  AND lease_until <= clock_timestamp() AND attempts >= %(max_attempts)s
"""
_CLAIM_QUEUE = """
WITH claimable AS (
  SELECT owner_id, node_id
  FROM nebula_graph.search_index_queue
  WHERE owner_id=%(owner_id)s AND attempts < %(max_attempts)s
    AND (%(node_id)s::text IS NULL OR node_id=%(node_id)s)
    AND ((status='pending' AND next_attempt_at <= clock_timestamp())
      OR (status='leased' AND lease_until <= clock_timestamp()))
  ORDER BY next_attempt_at, node_id
  FOR UPDATE SKIP LOCKED
  LIMIT %(limit)s
)
UPDATE nebula_graph.search_index_queue q
SET status='leased', attempts=q.attempts+1,
    lease_token=%(lease_token)s,
    lease_until=clock_timestamp() + make_interval(secs => %(lease_seconds)s),
    next_attempt_at=clock_timestamp(), last_error_code=NULL,
    updated_at=clock_timestamp()
FROM claimable c
WHERE q.owner_id=c.owner_id AND q.node_id=c.node_id
RETURNING q.owner_id, q.node_id, q.lease_token, q.attempts
"""
_BACKFILL_PAGE = """
SELECT DISTINCT (n.record->'properties'->>'id') COLLATE "C" AS node_id
FROM nebula_graph.read_nodes n
WHERE n.record->'properties'->>'owner_id'=%(owner_id)s
  AND (n.record->'properties'->>'id') COLLATE "C" > COALESCE(%(after_node_id)s, '') COLLATE "C"
  AND n.record->'properties'->>'node_type'=ANY(%(node_types)s::text[])
  AND n.record->'properties'->>'egress_policy'='shareable'
  AND NOT (n.record->'labels' ?| ARRAY['FounderGraphJob','InternalAudit'])
ORDER BY node_id
LIMIT %(row_limit)s
"""
_BACKFILL_ENQUEUE = """
INSERT INTO nebula_graph.search_index_queue(owner_id, node_id)
SELECT %(owner_id)s, ids.node_id
FROM unnest(%(node_ids)s::text[]) AS ids(node_id)
ON CONFLICT (owner_id, node_id) DO NOTHING
"""
_EXISTING_DOCUMENT = """
SELECT owner_id, element_id, node_id, node_type, search_text, document_hash,
       egress_policy, is_current, deleted, model_id
FROM nebula_graph.search_documents
WHERE owner_id=%(owner_id)s AND node_id=%(node_id)s
LIMIT 2
"""
_LEASED_ITEM = """
SELECT owner_id, node_id, lease_token
FROM nebula_graph.search_index_queue
WHERE owner_id=%(owner_id)s AND node_id=%(node_id)s
  AND status='leased' AND lease_token=%(lease_token)s
  AND lease_until > clock_timestamp()
FOR UPDATE
"""
_UPSERT_DOCUMENT = """
INSERT INTO nebula_graph.search_documents(
  owner_id, element_id, node_id, node_type, search_text, document_hash,
  egress_policy, is_current, deleted, model_id, embedding
) VALUES (
  %(owner_id)s, %(element_id)s, %(node_id)s, %(node_type)s, %(search_text)s,
  %(document_hash)s, 'shareable', true, false, %(model_id)s,
  %(embedding)s::nebula_search_extensions.vector
)
ON CONFLICT (owner_id, element_id) DO UPDATE SET
  node_id=EXCLUDED.node_id,
  node_type=EXCLUDED.node_type,
  search_text=EXCLUDED.search_text,
  document_hash=EXCLUDED.document_hash,
  egress_policy=EXCLUDED.egress_policy,
  is_current=EXCLUDED.is_current,
  deleted=EXCLUDED.deleted,
  model_id=EXCLUDED.model_id,
  embedding=EXCLUDED.embedding
WHERE nebula_graph.search_documents.node_id=EXCLUDED.node_id
"""
_DELETE_DOCUMENT = """
DELETE FROM nebula_graph.search_documents
WHERE owner_id=%(owner_id)s AND node_id=%(node_id)s
"""
_ACK_QUEUE = """
DELETE FROM nebula_graph.search_index_queue
WHERE owner_id=%(owner_id)s AND node_id=%(node_id)s
  AND status='leased' AND lease_token=%(lease_token)s
  AND lease_until > clock_timestamp()
RETURNING node_id
"""
_REQUEUE_CHANGED = """
UPDATE nebula_graph.search_index_queue
SET status=CASE WHEN attempts >= %(max_attempts)s THEN 'failed' ELSE 'pending' END,
    lease_token=NULL, lease_until=NULL,
    next_attempt_at=clock_timestamp(), last_error_code='source_changed',
    updated_at=clock_timestamp()
WHERE owner_id=%(owner_id)s AND node_id=%(node_id)s
  AND status='leased' AND lease_token=%(lease_token)s
  AND lease_until > clock_timestamp()
RETURNING node_id
"""
_FAIL_QUEUE = """
UPDATE nebula_graph.search_index_queue
SET status=CASE WHEN attempts >= %(max_attempts)s THEN 'failed' ELSE 'pending' END,
    lease_token=NULL, lease_until=NULL,
    next_attempt_at=clock_timestamp() + make_interval(secs => LEAST(300.0, 5.0 * power(2, attempts))),
    last_error_code=%(error_code)s, updated_at=clock_timestamp()
WHERE owner_id=%(owner_id)s AND node_id=%(node_id)s
  AND status='leased' AND lease_token=%(lease_token)s
  AND lease_until > clock_timestamp()
"""


def _value(row: Any, index: int, name: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(name)
    if isinstance(row, (tuple, list)) and len(row) > index:
        return row[index]
    return None


def _row_mapping(row: Any, names: tuple[str, ...]) -> dict[str, Any]:
    if isinstance(row, Mapping):
        return dict(row)
    if isinstance(row, (tuple, list)) and len(row) == len(names):
        return dict(zip(names, row, strict=True))
    raise GraphIndexUnavailable()


def _embedding(values: Sequence[float]) -> tuple[float, ...]:
    if not isinstance(values, (tuple, list)) or len(values) != 1024:
        raise GraphIndexInvalidRequest()
    result: list[float] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise GraphIndexInvalidRequest()
        try:
            number = float(value)
        except (OverflowError, TypeError, ValueError):
            raise GraphIndexInvalidRequest() from None
        if not math.isfinite(number):
            raise GraphIndexInvalidRequest()
        result.append(number)
    return tuple(result)


class PostgresGraphIndexPort:
    """Caller-owned Postgres queue/index writes and strict current projection reads."""

    def __init__(
        self,
        cursor: Any,
        fetch_rows: Callable[[str, Mapping[str, Any]], Sequence[Mapping[str, Any]]],
        *,
        owner_id: str,
    ) -> None:
        if not callable(getattr(cursor, "execute", None)) or not callable(getattr(cursor, "fetchall", None)):
            raise GraphIndexInvalidRequest()
        if not callable(fetch_rows):
            raise GraphIndexInvalidRequest()
        if not isinstance(owner_id, str) or not owner_id.strip() or len(owner_id.strip()) > 128:
            raise GraphIndexInvalidRequest()
        self._cursor = cursor
        self._fetch_rows = fetch_rows
        self.owner_id = owner_id.strip()
        self._node_row_cache: dict[tuple[str, tuple[str, ...], int], tuple[Mapping[str, Any], ...]] = {}
        self._search = PostgresGraphSearchPort(self._search_fetch_rows, owner_id=self.owner_id)

    def _search_fetch_rows(self, sql: str, params: Mapping[str, Any]) -> Sequence[Mapping[str, Any]]:
        if sql != _READ_NODE_ROWS:
            return self._fetch_rows(sql, params)
        node_ids = params.get("node_ids")
        row_limit = params.get("row_limit")
        if (
            not isinstance(node_ids, (list, tuple))
            or any(not isinstance(node_id, str) for node_id in node_ids)
            or type(row_limit) is not int
        ):
            return self._fetch_rows(sql, params)
        key = (self.owner_id, tuple(node_ids), row_limit)
        cached = self._node_row_cache.get(key)
        if cached is not None:
            return cached
        rows = tuple(self._fetch_rows(sql, params))
        self._node_row_cache[key] = rows
        return rows

    def claim_ready(
        self,
        *,
        lease_token: str,
        limit: int = 1,
        lease_seconds: int = 300,
        node_id: str | None = None,
    ) -> tuple[IndexLease, ...]:
        if (
            not isinstance(lease_token, str) or not _LEASE_TOKEN.fullmatch(lease_token)
            or type(limit) is not int or not 1 <= limit <= MAX_QUEUE_CLAIM
            or type(lease_seconds) is not int or not 30 <= lease_seconds <= 900
            or (node_id is not None and (
                not isinstance(node_id, str) or not node_id or len(node_id) > MAX_NODE_ID_LENGTH
                or node_id != node_id.strip() or limit != 1
            ))
        ):
            raise GraphIndexInvalidRequest()
        self._ensure_write_transaction()
        try:
            self._cursor.execute(_SOURCE_GENERATION, {"owner_id": self.owner_id})
            generation_rows = self._cursor.fetchall()
            if len(generation_rows) != 1:
                raise GraphIndexUnavailable()
            source_generation = _value(generation_rows[0], 0, "generation")
            if type(source_generation) is not int or source_generation < 0:
                raise GraphIndexUnavailable()
            self._cursor.execute(_EXPIRE_EXHAUSTED, {
                "owner_id": self.owner_id,
                "max_attempts": MAX_QUEUE_ATTEMPTS,
            })
            self._cursor.execute(_CLAIM_QUEUE, {
                "owner_id": self.owner_id,
                "lease_token": lease_token,
                "limit": limit,
                "lease_seconds": lease_seconds,
                "max_attempts": MAX_QUEUE_ATTEMPTS,
                "node_id": node_id,
            })
            rows = self._cursor.fetchall()
        except Exception:
            raise GraphIndexUnavailable() from None
        leases: list[IndexLease] = []
        for row in rows:
            item = _row_mapping(row, ("owner_id", "node_id", "lease_token", "attempts"))
            if (
                item.get("owner_id") != self.owner_id
                or not isinstance(item.get("node_id"), str) or not item["node_id"]
                or item.get("lease_token") != lease_token
                or type(item.get("attempts")) is not int
                or not 1 <= item["attempts"] <= MAX_QUEUE_ATTEMPTS
            ):
                raise GraphIndexUnavailable()
            leases.append(IndexLease(
                self.owner_id, item["node_id"], lease_token, item["attempts"], source_generation,
            ))
        if len(leases) > limit:
            raise GraphIndexUnavailable()
        return tuple(leases)

    def prepare_index_document(self, node_id: str) -> IndexPreparation:
        """Derive only a strictly current, shareable MCP-projected document."""
        if (
            not isinstance(node_id, str) or not node_id.strip() or len(node_id) > MAX_NODE_ID_LENGTH
            or node_id != node_id.strip()
        ):
            raise GraphIndexInvalidRequest()
        identifier = node_id.strip()
        self._node_row_cache.clear()
        try:
            view = self._search._fetcher.fetch(identifier, owner_id=self.owner_id)
            if (
                view.node_type == NodeType.RELATION_ASSERTION.value
                or McpReadSurface._project_view(view) is None
            ):
                return IndexPreparation(None, False)
            rows = tuple(self._fetch_rows(_INDEX_NODE_IDENTITY, {
                "owner_id": self.owner_id,
                "node_id": identifier,
            }))
            if len(rows) != 1 or not isinstance(rows[0], Mapping):
                return IndexPreparation(None, False)
            identity = _row_mapping(rows[0], ("element_id", "node_id", "owner_id", "node_type"))
            if (
                not isinstance(identity.get("element_id"), str) or not identity["element_id"]
                or identity.get("node_id") != identifier or identity.get("owner_id") != self.owner_id
                or identity.get("node_type") != view.node_type
            ):
                return IndexPreparation(None, False)
            if view.node_type == NodeType.RELATION_ASSERTION.value:
                return IndexPreparation(None, False)
            if view.node_type in {NodeType.IDEA.value, NodeType.ASSET.value}:
                # The strict MCP fetch above has already validated owner scope,
                # immutable revision lineage, currentness, and status. These
                # node types can be indexed from that canonical one-node view;
                # loading their graph neighborhood adds no indexing evidence.
                projected_view = view
            else:
                snapshot, node_views, result_ids = self._search._hydrate_snapshot(((
                    {"node_id": identifier}, view,
                ),), self.owner_id)
                current = GraphReadService.expand_ranked_candidates(
                    snapshot,
                    candidate_scores={identifier: 1.0},
                    owner_id=self.owner_id,
                    limit=1,
                    node_views=node_views,
                    result_node_ids=result_ids,
                )
                if not current.hits or current.hits[0].node.id != identifier:
                    return IndexPreparation(None, False)
                projected_view = node_views.get(identifier)
            projection = McpReadSurface._project_view(projected_view) if projected_view is not None else None
            if projection is None or projected_view.node_type == NodeType.RELATION_ASSERTION.value:
                return IndexPreparation(None, False)
            search_text = public_search_text(projected_view)
            if not search_text or len(search_text) > MAX_INDEX_TEXT_LENGTH:
                return IndexPreparation(None, False)
            document = IndexDocument(
                owner_id=self.owner_id,
                element_id=identity["element_id"],
                node_id=identifier,
                node_type=projected_view.node_type,
                search_text=search_text,
                document_hash=public_search_hash(projected_view),
            )
            return IndexPreparation(document, self._existing_document_matches(document))
        except GraphReadNotFoundError:
            return IndexPreparation(None, False)
        except GraphReadUnavailableError:
            raise GraphIndexUnavailable() from None
        except GraphReadError:
            raise GraphIndexUnavailable() from None
        except GraphIndexError:
            raise
        except Exception:
            raise GraphIndexUnavailable() from None

    def backfill_page(self, *, after_node_id: str | None = None, limit: int = 20) -> IndexBackfillPage:
        if type(limit) is not int or not 1 <= limit <= MAX_QUEUE_CLAIM:
            raise GraphIndexInvalidRequest()
        if after_node_id is not None and (
            not isinstance(after_node_id, str) or not after_node_id or len(after_node_id) > MAX_NODE_ID_LENGTH
        ):
            raise GraphIndexInvalidRequest()
        self._ensure_write_transaction()
        try:
            rows = tuple(self._fetch_rows(_BACKFILL_PAGE, {
                "owner_id": self.owner_id,
                "after_node_id": after_node_id,
                "node_types": list(INDEXABLE_NODE_TYPES),
                "row_limit": limit + 1,
            }))
        except Exception:
            raise GraphIndexUnavailable() from None
        if len(rows) > limit + 1:
            raise GraphIndexUnavailable()
        node_ids = tuple(_value(row, 0, "node_id") for row in rows[:limit])
        if (
            any(not isinstance(item, str) or not item or len(item) > MAX_NODE_ID_LENGTH for item in node_ids)
            or tuple(sorted(set(node_ids))) != node_ids
        ):
            raise GraphIndexUnavailable()
        next_cursor = node_ids[-1] if len(rows) > limit and node_ids else None
        if node_ids:
            try:
                self._cursor.execute(_BACKFILL_ENQUEUE, {"owner_id": self.owner_id, "node_ids": list(node_ids)})
            except Exception:
                raise GraphIndexUnavailable() from None
        return IndexBackfillPage(node_ids, next_cursor)

    def finish_item(
        self,
        lease: IndexLease,
        *,
        expected: IndexDocument | None,
        embedding: Sequence[float] | None,
    ) -> str:
        """Compare source generation after inference, then atomically upsert and acknowledge."""
        self._validate_lease(lease)
        if expected is not None:
            self._validate_document(expected, lease.node_id)
        vector = _embedding(embedding) if embedding is not None else None
        self._ensure_write_transaction()
        try:
            self._cursor.execute(_LEASED_ITEM, {
                "owner_id": self.owner_id,
                "node_id": lease.node_id,
                "lease_token": lease.lease_token,
            })
            locked = self._cursor.fetchall()
        except Exception:
            raise GraphIndexUnavailable() from None
        if len(locked) != 1:
            return "fenced"
        locked_row = _row_mapping(locked[0], ("owner_id", "node_id", "lease_token"))
        if (
            locked_row.get("owner_id") != lease.owner_id
            or locked_row.get("node_id") != lease.node_id
            or locked_row.get("lease_token") != lease.lease_token
        ):
            return "fenced"

        try:
            self._cursor.execute(_LOCK_SOURCE_GENERATION, {"owner_id": self.owner_id})
            generation_rows = self._cursor.fetchall()
        except Exception:
            raise GraphIndexUnavailable() from None
        if len(generation_rows) != 1:
            raise GraphIndexUnavailable()
        current_generation = _value(generation_rows[0], 0, "generation")
        if type(current_generation) is not int or current_generation < 0:
            raise GraphIndexUnavailable()
        if current_generation != lease.source_generation:
            return self._requeue_changed(lease)

        if expected is None:
            self._delete_document(lease.node_id)
            self._ack(lease)
            return "removed"
        if vector is None:
            if self._existing_document_matches(expected):
                self._ack(lease)
                return "unchanged"
            return self._requeue_changed(lease)
        self._upsert_document(expected, vector)
        self._ack(lease)
        return "indexed"

    def fail_item(self, lease: IndexLease, *, error_code: str) -> None:
        self._validate_lease(lease)
        if error_code not in _ERROR_CODES:
            raise GraphIndexInvalidRequest()
        self._ensure_write_transaction()
        try:
            self._cursor.execute(_FAIL_QUEUE, {
                "owner_id": self.owner_id,
                "node_id": lease.node_id,
                "lease_token": lease.lease_token,
                "error_code": error_code,
                "max_attempts": MAX_QUEUE_ATTEMPTS,
            })
        except Exception:
            raise GraphIndexUnavailable() from None

    def _existing_document_matches(self, expected: IndexDocument) -> bool:
        try:
            rows = tuple(self._fetch_rows(_EXISTING_DOCUMENT, {
                "owner_id": self.owner_id,
                "node_id": expected.node_id,
            }))
        except Exception:
            raise GraphIndexUnavailable() from None
        if len(rows) > 1:
            raise GraphIndexUnavailable()
        if not rows:
            return False
        row = _row_mapping(rows[0], (
            "owner_id", "element_id", "node_id", "node_type", "search_text", "document_hash",
            "egress_policy", "is_current", "deleted", "model_id",
        ))
        return (
            row.get("owner_id") == expected.owner_id
            and row.get("element_id") == expected.element_id
            and row.get("node_id") == expected.node_id
            and row.get("node_type") == expected.node_type
            and row.get("search_text") == expected.search_text
            and row.get("document_hash") == expected.document_hash
            and row.get("egress_policy") == "shareable"
            and row.get("is_current") is True
            and row.get("deleted") is False
            and row.get("model_id") == _EMBEDDING_MODEL
        )

    def _upsert_document(self, document: IndexDocument, vector: Sequence[float]) -> None:
        try:
            encoded = "[" + ",".join(format(value, ".8g") for value in vector) + "]"
            self._cursor.execute(_UPSERT_DOCUMENT, {
                "owner_id": document.owner_id,
                "element_id": document.element_id,
                "node_id": document.node_id,
                "node_type": document.node_type,
                "search_text": document.search_text,
                "document_hash": document.document_hash,
                "model_id": _EMBEDDING_MODEL,
                "embedding": encoded,
            })
        except Exception:
            raise GraphIndexUnavailable() from None

    def _delete_document(self, node_id: str) -> None:
        try:
            self._cursor.execute(_DELETE_DOCUMENT, {"owner_id": self.owner_id, "node_id": node_id})
        except Exception:
            raise GraphIndexUnavailable() from None

    def _ack(self, lease: IndexLease) -> None:
        try:
            self._cursor.execute(_ACK_QUEUE, {
                "owner_id": self.owner_id,
                "node_id": lease.node_id,
                "lease_token": lease.lease_token,
            })
            rows = self._cursor.fetchall()
        except Exception:
            raise GraphIndexUnavailable() from None
        if len(rows) != 1 or _value(rows[0], 0, "node_id") != lease.node_id:
            raise GraphIndexUnavailable()

    def _requeue_changed(self, lease: IndexLease) -> str:
        try:
            self._cursor.execute(_REQUEUE_CHANGED, {
                "owner_id": self.owner_id,
                "node_id": lease.node_id,
                "lease_token": lease.lease_token,
                "max_attempts": MAX_QUEUE_ATTEMPTS,
            })
            rows = self._cursor.fetchall()
        except Exception:
            raise GraphIndexUnavailable() from None
        if len(rows) != 1 or _value(rows[0], 0, "node_id") != lease.node_id:
            raise GraphIndexUnavailable()
        return "failed" if lease.attempts >= MAX_QUEUE_ATTEMPTS else "requeued"

    def _validate_lease(self, lease: IndexLease) -> None:
        if (
            not isinstance(lease, IndexLease) or lease.owner_id != self.owner_id
            or not isinstance(lease.node_id, str) or not lease.node_id
            or lease.node_id != lease.node_id.strip() or len(lease.node_id) > MAX_NODE_ID_LENGTH
            or not isinstance(lease.lease_token, str) or not _LEASE_TOKEN.fullmatch(lease.lease_token)
            or type(lease.attempts) is not int or not 1 <= lease.attempts <= MAX_QUEUE_ATTEMPTS
            or type(lease.source_generation) is not int or lease.source_generation < 0
        ):
            raise GraphIndexInvalidRequest()

    def _validate_document(self, document: IndexDocument, node_id: str) -> None:
        try:
            expected_hash = sha256(document.search_text.encode("utf-8")).hexdigest()
        except (AttributeError, UnicodeEncodeError):
            raise GraphIndexInvalidRequest() from None
        if (
            not isinstance(document, IndexDocument)
            or document.owner_id != self.owner_id
            or document.node_id != node_id
            or node_id != node_id.strip()
            or not isinstance(document.element_id, str) or not document.element_id or len(document.element_id) > 512
            or not isinstance(document.node_type, str) or document.node_type not in INDEXABLE_NODE_TYPES
            or not isinstance(document.search_text, str) or not document.search_text
            or len(document.search_text) > MAX_INDEX_TEXT_LENGTH or "\x00" in document.search_text
            or not isinstance(document.document_hash, str)
            or not re.fullmatch(r"[0-9a-f]{64}", document.document_hash)
            or expected_hash != document.document_hash
        ):
            raise GraphIndexInvalidRequest()

    def _ensure_write_transaction(self) -> None:
        try:
            self._cursor.execute(_LOCK_OWNER, {"lock_key": "nebula-write:" + self.owner_id})
            self._cursor.fetchall()
            self._cursor.execute(_TRANSACTION_ISOLATION)
            rows = self._cursor.fetchall()
        except Exception:
            raise GraphIndexUnavailable() from None
        if len(rows) != 1 or str(_value(rows[0], 0, "transaction_isolation")).casefold() != "read committed":
            raise GraphIndexUnavailable()


__all__ = [
    "GraphIndexError", "GraphIndexInvalidRequest", "GraphIndexUnavailable", "IndexBackfillPage",
    "IndexDocument", "IndexLease", "IndexPreparation", "INDEXABLE_NODE_TYPES", "MAX_INDEX_TEXT_LENGTH",
    "MAX_QUEUE_ATTEMPTS", "MAX_QUEUE_CLAIM", "PostgresGraphIndexPort",
]
