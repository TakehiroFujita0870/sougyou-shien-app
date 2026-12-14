"""Async Cloudflare AI orchestration for the private Postgres graph search.

Every Postgres phase owns a short read-only transaction. Inference only runs
after the request has passed owner, input, and explicit-scope checks, and no
database connection remains open while ``env.AI.run`` is awaited.
"""
from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

import database as default_database
from lexical import japanese_lexical_query
from nebula.founder_graph_postgres_search import (
    PostgresGraphSearchPort,
    _EMBEDDING_MODEL,
    _RERANK_LIMIT,
)
from nebula.founder_graph_mcp import McpReadError
from nebula.founder_graph_read import (
    GraphReadError,
    GraphReadNotFoundError,
    SearchPage,
    SearchHit,
    GraphReadUnavailableError,
)


INFERENCE_SCOPE = "shareable-only-v1"
MODEL_IDS = {
    "query_embedding": _EMBEDDING_MODEL,
    "context_reranker": "@cf/baai/bge-reranker-base",
}
_GENERIC_UNAVAILABLE = "search is unavailable"


def _unavailable() -> GraphReadUnavailableError:
    return GraphReadUnavailableError(_GENERIC_UNAVAILABLE)


def _finite_number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _unavailable()
    try:
        normalized = float(value)
    except (OverflowError, TypeError, ValueError):
        raise _unavailable() from None
    if not math.isfinite(normalized):
        raise _unavailable()
    return normalized


def _pyodide_to_javascript(value: Any) -> Any:
    """Convert Python dicts to JS Objects at the Workers AI FFI boundary."""
    from js import Object
    from pyodide.ffi import to_js

    return to_js(value, dict_converter=Object.fromEntries)


def _javascript_to_python(value: Any) -> Any:
    """Materialize Workers AI JsProxy results before validating their shape."""
    to_python = getattr(value, "to_py", None)
    if not callable(to_python):
        return value
    try:
        return to_python()
    finally:
        destroy = getattr(value, "destroy", None)
        if callable(destroy):
            destroy()


def _fetch_rows(cursor: Any) -> Callable[[str, Mapping[str, Any]], Sequence[Mapping[str, Any]]]:
    def fetch_rows(sql: str, params: Mapping[str, Any]) -> Sequence[Mapping[str, Any]]:
        cursor.execute(sql, params)
        if cursor.description is None:
            return ()
        columns = [column[0] for column in cursor.description]
        return tuple(dict(zip(columns, row)) for row in cursor.fetchall())

    return fetch_rows


def _embedding_vector(result: Any) -> tuple[float, ...]:
    if not isinstance(result, Mapping):
        raise _unavailable()
    shape = result.get("shape")
    if shape is not None and (
        not isinstance(shape, (list, tuple))
        or len(shape) != 2
        or type(shape[0]) is not int
        or type(shape[1]) is not int
        or tuple(shape) != (1, 1024)
    ):
        raise _unavailable()
    data = result.get("data")
    if not isinstance(data, (list, tuple)) or len(data) != 1:
        raise _unavailable()
    vector = data[0]
    if not isinstance(vector, (list, tuple)) or len(vector) != 1024:
        raise _unavailable()
    return tuple(_finite_number(value) for value in vector)


def _ordered_rerank_scores(result: Any, *, context_count: int) -> tuple[float, ...]:
    if not isinstance(result, Mapping):
        raise _unavailable()
    ranked = result.get("response")
    if not isinstance(ranked, (list, tuple)) or len(ranked) != context_count:
        raise _unavailable()
    scores: list[float | None] = [None] * context_count
    for item in ranked:
        if not isinstance(item, Mapping):
            raise _unavailable()
        index = item.get("id")
        score = item.get("score")
        if (
            type(index) is not int
            or not 0 <= index < context_count
            or scores[index] is not None
        ):
            raise _unavailable()
        scores[index] = _finite_number(score)
    if any(score is None for score in scores):
        raise _unavailable()
    return tuple(score for score in scores if score is not None)


async def _run_ai(
    ai: Any,
    model_id: str,
    payload: Mapping[str, Any],
    *,
    input_converter: Callable[[Any], Any],
    output_converter: Callable[[Any], Any],
) -> Any:
    try:
        js_payload = input_converter(dict(payload))
        js_result = await ai.run(model_id, js_payload)
        return output_converter(js_result)
    except Exception:
        raise _unavailable() from None


async def search_graph(
    env: Any,
    *,
    query: str,
    owner_id: str,
    limit: int = 20,
    cursor: str | None = None,
    timeout_ms: int = 1_000,
    database: Any = default_database,
    query_tokenizer: Callable[[str], str] = japanese_lexical_query,
    input_converter: Callable[[Any], Any] = _pyodide_to_javascript,
    output_converter: Callable[[Any], Any] = _javascript_to_python,
    result_projector: Callable[[SearchPage, Callable[..., Any]], Any] | None = None,
) -> Any:
    """Run owner-scoped hybrid retrieval with no DB connection held in inference.

    ``database`` and both conversion functions are injectable so CPython tests
    can exercise the orchestration without a real Worker binding or database.
    """
    normalized_owner, normalized_query = PostgresGraphSearchPort._validate_basic_request(
        query,
        owner_id=owner_id,
        limit=limit,
        cursor=cursor,
        timeout_ms=timeout_ms,
    )
    expected_owner = getattr(database, "OWNER_ID", None)
    if not isinstance(expected_owner, str) or not expected_owner.strip():
        raise _unavailable()
    if normalized_owner != expected_owner:
        raise GraphReadNotFoundError("node was not found")
    if (
        not callable(query_tokenizer)
        or not callable(input_converter)
        or not callable(output_converter)
        or result_projector is not None and not callable(result_projector)
    ):
        raise _unavailable()

    try:
        lexical_query = query_tokenizer(normalized_query)
    except Exception:
        raise GraphReadError("query has no lexical terms") from None
    if not isinstance(lexical_query, str) or not lexical_query or len(lexical_query) > 8192:
        raise GraphReadError("query has invalid lexical terms")

    try:
        scope = getattr(env, "SEARCH_INFERENCE_SCOPE", None)
        ai = getattr(env, "AI", None)
        run = getattr(ai, "run", None)
        cursor_transaction = getattr(database, "cursor_transaction", None)
    except Exception:
        raise _unavailable() from None
    if scope != INFERENCE_SCOPE or not callable(run) or not callable(cursor_transaction):
        raise _unavailable()

    embedding_result = await _run_ai(
        ai,
        MODEL_IDS["query_embedding"],
        {"text": [normalized_query]},
        input_converter=input_converter,
        output_converter=output_converter,
    )
    embedding = _embedding_vector(embedding_result)

    exact_continuation_id: str | None = None
    search_cursor = cursor
    try:
        async with cursor_transaction(env, write=False) as read_cursor:
            port = PostgresGraphSearchPort(
                _fetch_rows(read_cursor),
                owner_id=normalized_owner,
                query_tokenizer=query_tokenizer,
            )
            exact_title = port.exact_title_match(
                normalized_query,
                owner_id=normalized_owner,
                lexical_query=lexical_query,
            )
            first_page = cursor is None or not cursor.lstrip("0")
            if exact_title is not None and first_page:
                exact_page = SearchPage(
                    (SearchHit(exact_title, 1.0, (), (), ()),),
                    "1",
                )
                if result_projector is None:
                    return exact_page
                return result_projector(exact_page, _fetch_rows(read_cursor))
            if exact_title is not None:
                exact_continuation_id = exact_title.id
                try:
                    search_cursor = str(max(0, int(cursor) - 1))
                except (TypeError, ValueError, OverflowError):
                    raise GraphReadError("cursor must be a non-negative integer") from None
            prepared = port.prepare_search(
                normalized_query,
                owner_id=normalized_owner,
                embedding=embedding,
                limit=limit,
                cursor=search_cursor,
                timeout_ms=timeout_ms,
                exclude_result_ids=(exact_continuation_id,) if exact_continuation_id else (),
                expansion_seed_ids=(exact_continuation_id,) if exact_continuation_id else (),
            )
    except (GraphReadError, GraphReadNotFoundError):
        raise
    except Exception:
        raise _unavailable() from None

    contexts = prepared.rerank_contexts
    rerank_ids = prepared.rerank_ids
    if (
        not isinstance(contexts, (list, tuple))
        or not isinstance(rerank_ids, (list, tuple))
        or len(contexts) != len(rerank_ids)
        or len(contexts) > _RERANK_LIMIT
        or any(not isinstance(context, str) for context in contexts)
    ):
        raise _unavailable()

    rerank_scores: tuple[float, ...] | None = None
    if contexts:
        rerank_result = await _run_ai(
            ai,
            MODEL_IDS["context_reranker"],
            {
                "query": normalized_query,
                "contexts": [{"text": context} for context in contexts],
                "top_k": len(contexts),
            },
            input_converter=input_converter,
            output_converter=output_converter,
        )
        rerank_scores = _ordered_rerank_scores(rerank_result, context_count=len(contexts))

    try:
        async with cursor_transaction(env, write=False) as read_cursor:
            port = PostgresGraphSearchPort(
                _fetch_rows(read_cursor),
                owner_id=normalized_owner,
                query_tokenizer=query_tokenizer,
            )
            page = port.finish_search(prepared, rerank_scores=rerank_scores, timeout_ms=timeout_ms)
            if exact_continuation_id is not None and page.next_cursor is not None:
                try:
                    external_cursor = str(int(page.next_cursor) + 1)
                except (TypeError, ValueError, OverflowError):
                    raise GraphReadError("search returned an invalid continuation cursor") from None
                page = SearchPage(page.hits, external_cursor)
            if result_projector is None:
                return page
            return result_projector(page, _fetch_rows(read_cursor))
    except (GraphReadError, GraphReadNotFoundError, McpReadError):
        raise
    except Exception:
        raise _unavailable() from None
