"""Canonical MCP projection bridge for asynchronous Postgres graph search."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

import database as default_database
from nebula.founder_graph_mcp import McpReadSurface
from nebula.founder_graph_postgres_brief_read import PostgresGraphBriefReadService
from nebula.founder_graph_postgres_mcp_read import PostgresGraphReadPort
from nebula.founder_graph_postgres_search import PostgresGraphSearchPort
from nebula.founder_graph_read import (
    GraphReadError,
    GraphReadNotFoundError,
    GraphReadUnavailableError,
    SearchPage,
)
from search_runtime import INFERENCE_SCOPE, search_graph


_GENERIC_UNAVAILABLE = "search is unavailable"
_MAX_CLOUD_PAGE_SIZE = 3


def _unavailable() -> GraphReadUnavailableError:
    return GraphReadUnavailableError(_GENERIC_UNAVAILABLE)


def _normalized_owner(database: Any, owner_id: Any) -> str:
    try:
        expected = getattr(database, "OWNER_ID", None)
    except Exception:
        raise _unavailable() from None
    if not isinstance(expected, str) or not expected.strip():
        raise _unavailable()
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise GraphReadError("owner_id is required")
    owner = owner_id.strip()
    if owner != expected.strip():
        raise GraphReadNotFoundError("node was not found")
    return owner


class _McpSearchReads:
    """Compose a finished page with the canonical current-shareable fetchers."""

    def __init__(
        self,
        *,
        owner_id: str,
        page: SearchPage,
        fetch_rows: Callable[[str, Mapping[str, Any]], Sequence[Mapping[str, Any]]],
    ) -> None:
        self.owner_id = owner_id
        self._page = page
        self._fetcher = PostgresGraphReadPort(fetch_rows, owner_id=owner_id)
        self._brief_reader = PostgresGraphBriefReadService(fetch_rows, owner_id=owner_id)

    def search(
        self,
        query: str,
        *,
        owner_id: str,
        limit: int = 20,
        cursor: str | None = None,
    ) -> SearchPage:
        normalized_owner, _ = PostgresGraphSearchPort._validate_basic_request(
            query,
            owner_id=owner_id,
            limit=limit,
            cursor=cursor,
            timeout_ms=1_000,
        )
        if normalized_owner != self.owner_id:
            raise GraphReadNotFoundError("node was not found")
        if type(limit) is not int or not 1 <= limit <= 20:
            raise GraphReadError("limit must be between 1 and 20")
        return self._page

    def fetch(self, node_id: str, *, owner_id: str):
        return self._fetcher.fetch(node_id, owner_id=owner_id)

    def fetch_idea_brief(self, idea_id: str, *, owner_id: str):
        return self._brief_reader.fetch_idea_brief(idea_id, owner_id=owner_id)


def _empty_fetch_rows(
    _sql: str,
    _params: Mapping[str, Any],
) -> Sequence[Mapping[str, Any]]:
    return ()


def _validate_search_payload(payload: Any, *, owner_id: str) -> None:
    # Reuse MCP's unknown-key and runtime validation before search_graph can
    # call Workers AI. The empty page avoids any read during this preflight.
    reads = _McpSearchReads(
        owner_id=owner_id,
        page=SearchPage((), None),
        fetch_rows=_empty_fetch_rows,
    )
    McpReadSurface(reads).call("search", payload, owner_id=owner_id)


async def search_mcp(
    env: Any,
    payload: Mapping[str, Any],
    *,
    owner_id: str,
    database: Any = default_database,
    search_graph_runner: Callable[..., Any] = search_graph,
) -> dict[str, Any]:
    """Run hybrid search and project its page through the existing MCP surface.

    The projector runs in search_graph's final read-only transaction, so path,
    evidence, currentness, egress and brief readers use the same snapshot as the
    final search page. No database connection is held during AI inference.
    """
    owner = _normalized_owner(database, owner_id)
    if not callable(search_graph_runner):
        raise _unavailable()
    _validate_search_payload(payload, owner_id=owner)
    try:
        if getattr(env, "SEARCH_INFERENCE_SCOPE", None) != INFERENCE_SCOPE:
            raise _unavailable()
        ai = getattr(env, "AI", None)
        transaction = getattr(database, "cursor_transaction", None)
        if not callable(getattr(ai, "run", None)) or not callable(transaction):
            raise _unavailable()
    except GraphReadUnavailableError:
        raise
    except Exception:
        raise _unavailable() from None

    def project(page: SearchPage, fetch_rows: Callable[..., Any]) -> dict[str, Any]:
        if not isinstance(page, SearchPage) or not callable(fetch_rows):
            raise _unavailable()
        reads = _McpSearchReads(owner_id=owner, page=page, fetch_rows=fetch_rows)
        return McpReadSurface(reads).call("search", payload, owner_id=owner)

    query = payload["query"]
    # Proving every returned path consumes Worker CPU. The search port builds
    # its continuation from the number actually returned.
    limit = min(payload.get("limit", 20), _MAX_CLOUD_PAGE_SIZE)
    cursor = payload.get("cursor")
    result = await search_graph_runner(
        env,
        query=query,
        owner_id=owner,
        limit=limit,
        cursor=cursor,
        database=database,
        result_projector=project,
    )
    if not isinstance(result, Mapping):
        raise _unavailable()
    return dict(result)


__all__ = ["search_mcp"]
