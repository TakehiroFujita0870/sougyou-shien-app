"""Bounded Cloudflare AI index queue processing for current shareable graph data."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import database as default_database
from diagnostics import record_mcp_failure
from nebula.founder_graph_postgres_index import (
    GraphIndexError,
    GraphIndexInvalidRequest,
    GraphIndexUnavailable,
    IndexBackfillPage,
    IndexLease,
    MAX_NODE_ID_LENGTH,
    PostgresGraphIndexPort,
)
from search_runtime import (
    INFERENCE_SCOPE,
    MODEL_IDS,
    _embedding_vector,
    _javascript_to_python,
    _pyodide_to_javascript,
    _run_ai,
)


MAX_INDEX_BATCH = 20
_GENERIC_UNAVAILABLE = "search indexing is unavailable"


class _AIUnavailable(Exception):
    pass


class _InvalidEmbedding(Exception):
    pass


@dataclass(frozen=True, slots=True)
class IndexRunResult:
    status: str
    claimed: int
    indexed: int
    unchanged: int
    removed: int
    requeued: int
    failed: int


def _fetch_rows(cursor: Any) -> Callable[[str, Mapping[str, Any]], Sequence[Mapping[str, Any]]]:
    def fetch_rows(sql: str, params: Mapping[str, Any]) -> Sequence[Mapping[str, Any]]:
        cursor.execute(sql, params)
        if cursor.description is None:
            return ()
        columns = [column[0] for column in cursor.description]
        return tuple(dict(zip(columns, row)) for row in cursor.fetchall())

    return fetch_rows


def _owner(database: Any, owner_id: Any) -> str:
    expected = getattr(database, "OWNER_ID", None)
    if not isinstance(expected, str) or not expected.strip():
        raise GraphIndexUnavailable(_GENERIC_UNAVAILABLE)
    if not isinstance(owner_id, str) or not owner_id.strip() or len(owner_id.strip()) > 128:
        raise GraphIndexInvalidRequest("owner is invalid")
    normalized = owner_id.strip()
    if normalized != expected:
        raise GraphIndexInvalidRequest("owner is invalid")
    return normalized


def _scope_enabled(env: Any) -> bool:
    try:
        return getattr(env, "SEARCH_INFERENCE_SCOPE", None) == INFERENCE_SCOPE
    except Exception:
        return False


def _ai_binding(env: Any) -> Any:
    try:
        ai = getattr(env, "AI", None)
        if not callable(getattr(ai, "run", None)):
            return None
        return ai
    except Exception:
        return None


def _unavailable() -> GraphIndexUnavailable:
    return GraphIndexUnavailable(_GENERIC_UNAVAILABLE)


def _diagnose_index_failure(error: Exception) -> None:
    try:
        record_mcp_failure(error, "search_index")
    except Exception:
        pass


async def _embed_document(
    ai: Any,
    text: str,
    *,
    input_converter: Callable[[Any], Any],
    output_converter: Callable[[Any], Any],
) -> tuple[float, ...]:
    try:
        result = await _run_ai(
            ai,
            MODEL_IDS["query_embedding"],
            {"text": [text]},
            input_converter=input_converter,
            output_converter=output_converter,
        )
    except Exception:
        raise _AIUnavailable() from None
    try:
        return _embedding_vector(result)
    except Exception:
        raise _InvalidEmbedding() from None


async def _record_failure(database: Any, env: Any, owner_id: str, lease: IndexLease, code: str) -> None:
    try:
        async with database.cursor_transaction(env, write=True) as cursor:
            PostgresGraphIndexPort(cursor, _fetch_rows(cursor), owner_id=owner_id).fail_item(
                lease, error_code=code,
            )
        return
    except GraphIndexUnavailable as error:
        _diagnose_index_failure(error)
        return
    except GraphIndexError:
        return
    except Exception as error:
        _diagnose_index_failure(error)
        return


async def index_committed_record(env: Any, receipt: Any) -> str:
    """Refresh only the saved revision. The queue rechecks sharing before inference."""
    target_id = getattr(receipt, "target_id", None)
    if (
        not isinstance(target_id, str) or not target_id or target_id != target_id.strip()
        or len(target_id) > MAX_NODE_ID_LENGTH
    ):
        return "unavailable"
    try:
        result = await process_index_queue(
            env, owner_id=default_database.OWNER_ID, limit=1, node_id=target_id,
        )
        if result.claimed == 0:
            return "not_attempted"
        if result.failed:
            return "unavailable"
        if result.indexed or result.unchanged:
            return "indexed"
        if result.removed:
            return "not_indexable"
        return "pending"
    except Exception:
        return "unavailable"


async def process_index_queue(
    env: Any,
    *,
    owner_id: str,
    limit: int = 1,
    node_id: str | None = None,
    database: Any = default_database,
    input_converter: Callable[[Any], Any] = _pyodide_to_javascript,
    output_converter: Callable[[Any], Any] = _javascript_to_python,
) -> IndexRunResult:
    """Claim a small owner queue, infer with no DB connection open, then revalidate."""
    owner = _owner(database, owner_id)
    if type(limit) is not int or not 1 <= limit <= MAX_INDEX_BATCH:
        raise GraphIndexInvalidRequest("index batch is invalid")
    if node_id is not None and (
        not isinstance(node_id, str) or not node_id or len(node_id) > MAX_NODE_ID_LENGTH
        or node_id != node_id.strip() or limit != 1
    ):
        raise GraphIndexInvalidRequest("index node is invalid")
    if not callable(input_converter) or not callable(output_converter):
        raise GraphIndexInvalidRequest("AI conversion boundary is invalid")
    if not _scope_enabled(env):
        raise _unavailable()
    ai = _ai_binding(env)
    if ai is None:
        raise _unavailable()
    cursor_transaction = getattr(database, "cursor_transaction", None)
    if not callable(cursor_transaction):
        raise _unavailable()

    lease_token = uuid4().hex
    try:
        async with cursor_transaction(env, write=True) as cursor:
            leases = PostgresGraphIndexPort(cursor, _fetch_rows(cursor), owner_id=owner).claim_ready(
                lease_token=lease_token,
                limit=limit,
                node_id=node_id,
            )
    except GraphIndexUnavailable as error:
        _diagnose_index_failure(error)
        raise
    except GraphIndexError:
        raise
    except Exception as error:
        _diagnose_index_failure(error)
        raise _unavailable() from None

    indexed = unchanged = removed = requeued = failed = 0
    for lease in leases:
        try:
            async with cursor_transaction(env, write=False) as cursor:
                preparation = PostgresGraphIndexPort(
                    cursor, _fetch_rows(cursor), owner_id=owner,
                ).prepare_index_document(lease.node_id)
        except GraphIndexUnavailable as error:
            _diagnose_index_failure(error)
            await _record_failure(database, env, owner, lease, "database_unavailable")
            failed += 1
            continue
        except GraphIndexError:
            await _record_failure(database, env, owner, lease, "database_unavailable")
            failed += 1
            continue
        except Exception as error:
            _diagnose_index_failure(error)
            await _record_failure(database, env, owner, lease, "database_unavailable")
            failed += 1
            continue

        document = preparation.document
        if document is None or preparation.unchanged:
            try:
                async with cursor_transaction(env, write=True) as cursor:
                    outcome = PostgresGraphIndexPort(
                        cursor, _fetch_rows(cursor), owner_id=owner,
                    ).finish_item(lease, expected=document, embedding=None)
            except GraphIndexUnavailable as error:
                _diagnose_index_failure(error)
                await _record_failure(database, env, owner, lease, "database_unavailable")
                failed += 1
                continue
            except Exception as error:
                _diagnose_index_failure(error)
                await _record_failure(database, env, owner, lease, "database_unavailable")
                failed += 1
                continue
        else:
            try:
                vector = await _embed_document(
                    ai,
                    document.search_text,
                    input_converter=input_converter,
                    output_converter=output_converter,
                )
            except _InvalidEmbedding:
                await _record_failure(database, env, owner, lease, "invalid_embedding")
                failed += 1
                continue
            except _AIUnavailable:
                await _record_failure(database, env, owner, lease, "ai_unavailable")
                failed += 1
                continue
            except Exception:
                await _record_failure(database, env, owner, lease, "ai_unavailable")
                failed += 1
                continue
            try:
                async with cursor_transaction(env, write=True) as cursor:
                    outcome = PostgresGraphIndexPort(
                        cursor, _fetch_rows(cursor), owner_id=owner,
                    ).finish_item(lease, expected=document, embedding=vector)
            except GraphIndexUnavailable as error:
                _diagnose_index_failure(error)
                await _record_failure(database, env, owner, lease, "database_unavailable")
                failed += 1
                continue
            except GraphIndexError:
                await _record_failure(database, env, owner, lease, "database_unavailable")
                failed += 1
                continue
            except Exception as error:
                _diagnose_index_failure(error)
                await _record_failure(database, env, owner, lease, "database_unavailable")
                failed += 1
                continue

        if outcome == "indexed":
            indexed += 1
        elif outcome == "unchanged":
            unchanged += 1
        elif outcome == "removed":
            removed += 1
        elif outcome == "requeued":
            requeued += 1
        elif outcome == "failed":
            failed += 1
        else:
            # A fenced worker did not make an index or queue state change.
            requeued += 1

    status = "partial" if failed else "ok"
    return IndexRunResult(status, len(leases), indexed, unchanged, removed, requeued, failed)


async def queue_index_backfill_page(
    env: Any,
    *,
    owner_id: str,
    after_node_id: str | None = None,
    limit: int = MAX_INDEX_BATCH,
    database: Any = default_database,
) -> IndexBackfillPage:
    """Enqueue one caller-resumable keyset page without reading or sending node text."""
    owner = _owner(database, owner_id)
    if type(limit) is not int or not 1 <= limit <= MAX_INDEX_BATCH:
        raise GraphIndexInvalidRequest("backfill page is invalid")
    if after_node_id is not None and (
        not isinstance(after_node_id, str) or not after_node_id or len(after_node_id) > 200
    ):
        raise GraphIndexInvalidRequest("backfill cursor is invalid")
    if not _scope_enabled(env):
        raise _unavailable()
    cursor_transaction = getattr(database, "cursor_transaction", None)
    if not callable(cursor_transaction):
        raise _unavailable()
    try:
        async with cursor_transaction(env, write=True) as cursor:
            return PostgresGraphIndexPort(cursor, _fetch_rows(cursor), owner_id=owner).backfill_page(
                after_node_id=after_node_id,
                limit=limit,
            )
    except GraphIndexError:
        raise
    except Exception:
        raise _unavailable() from None


__all__ = ["IndexRunResult", "process_index_queue", "queue_index_backfill_page"]
