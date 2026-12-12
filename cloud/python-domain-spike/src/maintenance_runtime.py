"""Bounded maintenance orchestration for search indexing and saved graph jobs."""
from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import candidate_runtime
import database as default_database
from index_runtime import process_index_queue
from search_runtime import INFERENCE_SCOPE
from nebula.founder_graph_job_store import JobState
from nebula.founder_graph_postgres_idea_workspace import PostgresIdeaCommandWorkspace
from nebula.founder_graph_postgres_job_store import PostgresFounderGraphJobStore


MAX_MAINTENANCE_BATCH = 20


def _limit(value: Any) -> int | None:
    if type(value) is not int or value < 1:
        return None
    return min(value, MAX_MAINTENANCE_BATCH)


def _owner(database: Any) -> str | None:
    try:
        value = getattr(database, "OWNER_ID", None)
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > 128:
            return None
        return value.strip()
    except Exception:
        return None


def _instant(value: datetime | None) -> datetime | None:
    if value is None:
        return datetime.now(timezone.utc)
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        return None
    return value.astimezone(timezone.utc)


def _result() -> dict[str, Any]:
    return {
        "status": "ok",
        "index": {
            "status": "skipped",
            "claimed": 0,
            "succeeded": 0,
            "held": 0,
            "failed": 0,
            "indexed": 0,
            "unchanged": 0,
            "removed": 0,
            "requeued": 0,
        },
        "graph": {
            "status": "ok",
            "inspected": 0,
            "eligible": 0,
            "succeeded": 0,
            "held": 0,
            "failed": 0,
        },
    }


def _set_index_unavailable(result: dict[str, Any]) -> None:
    result["index"].update(status="unavailable", failed=1)


def _set_graph_unavailable(result: dict[str, Any]) -> None:
    result["graph"].update(status="unavailable", failed=1)


def _state(job: Any) -> str | None:
    try:
        value = getattr(job, "state", None)
        value = getattr(value, "value", value)
        return value if isinstance(value, str) else None
    except Exception:
        return None


def _eligible(job: Any, *, owner_id: str, now: datetime) -> bool:
    try:
        if getattr(job, "owner_id", None) != owner_id:
            return False
        identifier = getattr(job, "id", None)
        if not isinstance(identifier, str) or not identifier:
            return False
        if _state(job) != JobState.PENDING.value:
            return False
        if getattr(job, "candidate_payload_persisted", None) is not True:
            return False
        available_at = getattr(job, "available_at", None)
        if not isinstance(available_at, datetime) or available_at.tzinfo is None:
            return False
        if available_at.utcoffset() is None:
            return False
        return available_at.astimezone(timezone.utc) <= now
    except Exception:
        return False


def _ensure_owner_write_lock(cursor: Any, owner_id: str) -> None:
    """Take the shared owner lock before rechecking a ready candidate job."""
    PostgresIdeaCommandWorkspace(cursor, owner_id).ensure_write_transaction()


def _index_counts(value: Any, limit: int) -> dict[str, Any] | None:
    try:
        status = getattr(value, "status", None)
        if status not in {"ok", "partial"}:
            return None
        counts = {}
        for key in ("claimed", "indexed", "unchanged", "removed", "requeued", "failed"):
            count = getattr(value, key, None)
            if type(count) is not int or not 0 <= count <= limit:
                return None
            counts[key] = count
        if counts["claimed"] != sum(
            counts[key] for key in ("indexed", "unchanged", "removed", "requeued", "failed")
        ):
            return None
        counts["succeeded"] = counts["indexed"] + counts["unchanged"] + counts["removed"]
        counts["held"] = counts["requeued"]
        counts["status"] = status
        return counts
    except Exception:
        return None


def _refresh_overall_status(result: dict[str, Any]) -> None:
    if any(result[key]["status"] in {"partial", "unavailable"} for key in ("index", "graph")):
        result["status"] = "partial"


async def run_maintenance(
    env: Any,
    *,
    index_limit: int = 5,
    graph_limit: int = 20,
    database: Any = default_database,
    index_runner: Callable[..., Any] = process_index_queue,
    job_store_factory: Callable[..., Any] | None = None,
    processor_factory: Callable[[Any], Any] | None = None,
    owner_lock: Callable[[Any, str], Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run bounded indexing and only due, persisted-candidate graph jobs.

    Search indexing is gated by the exact inference-consent scope. Graph jobs
    consume already-persisted candidate payloads and never call an AI provider.
    The ready-candidate read closes before each write transaction; the owner
    lock is acquired before the same job is re-read and revalidated.
    """
    result = _result()
    owner_id = _owner(database)
    try:
        transaction = getattr(database, "cursor_transaction", None)
    except Exception:
        transaction = None
    if owner_id is None or not callable(transaction):
        _set_index_unavailable(result)
        _set_graph_unavailable(result)
        _refresh_overall_status(result)
        return result

    normalized_index_limit = _limit(index_limit)
    normalized_graph_limit = _limit(graph_limit)
    instant = _instant(now)

    # Inference consent gates the index queue and its database/AI work.
    try:
        scope_enabled = getattr(env, "SEARCH_INFERENCE_SCOPE", None) == INFERENCE_SCOPE
    except Exception:
        scope_enabled = False
    if scope_enabled:
        if normalized_index_limit is None or not callable(index_runner):
            _set_index_unavailable(result)
        else:
            try:
                index_result = await index_runner(
                    env,
                    owner_id=owner_id,
                    limit=normalized_index_limit,
                    database=database,
                )
            except Exception:
                _set_index_unavailable(result)
            else:
                safe_counts = _index_counts(index_result, normalized_index_limit)
                if safe_counts is None:
                    _set_index_unavailable(result)
                else:
                    result["index"] = safe_counts

    if normalized_graph_limit is None or instant is None:
        _set_graph_unavailable(result)
        _refresh_overall_status(result)
        return result

    store_factory = (
        PostgresFounderGraphJobStore if job_store_factory is None else job_store_factory
    )
    make_processor = candidate_runtime._processor if processor_factory is None else processor_factory
    acquire_owner_lock = _ensure_owner_write_lock if owner_lock is None else owner_lock
    if not callable(store_factory) or not callable(make_processor) or not callable(acquire_owner_lock):
        _set_graph_unavailable(result)
        _refresh_overall_status(result)
        return result

    try:
        async with transaction(env, write=False) as cursor:
            jobs = tuple(store_factory(cursor, owner_id=owner_id).list_ready_candidate_jobs(
                limit=normalized_graph_limit,
                now=instant,
            ))
            if len(jobs) > normalized_graph_limit:
                raise ValueError
    except Exception:
        _set_graph_unavailable(result)
        _refresh_overall_status(result)
        return result

    graph = result["graph"]
    graph["inspected"] = len(jobs)
    for job in jobs:
        if not _eligible(job, owner_id=owner_id, now=instant):
            graph["held"] += 1
            continue
        graph["eligible"] += 1
        try:
            ready_after_lock = False
            async with transaction(env, write=True) as cursor:
                acquire_owner_lock(cursor, owner_id)
                current_job = store_factory(cursor, owner_id=owner_id).get(job.id)
                ready_after_lock = _eligible(current_job, owner_id=owner_id, now=instant)
                if ready_after_lock:
                    processed = make_processor(cursor).process_specific(
                        job.id,
                        raw_manifest=None,
                    )
                else:
                    processed = None
            if not ready_after_lock:
                graph["held"] += 1
                continue
            state = _state(processed) if processed is not None else None
            if state == JobState.SUCCEEDED.value:
                graph["succeeded"] += 1
            elif state == JobState.FAILED.value:
                graph["failed"] += 1
            else:
                # A concurrent claim, stale job, or retryable state is not success.
                graph["held"] += 1
        except Exception:
            # Exception text can contain private graph data or SQL details.
            graph["failed"] += 1

    if graph["failed"]:
        graph["status"] = "partial"
    _refresh_overall_status(result)
    return result


__all__ = ["INFERENCE_SCOPE", "MAX_MAINTENANCE_BATCH", "run_maintenance", "run_scheduled_maintenance"]


async def run_scheduled_maintenance(env: Any, cron: str) -> Any:
    """Index small updates frequently; retry saved graph work only once daily."""
    if cron == "0 1 * * *":
        return await run_maintenance(env)
    if cron == "*/15 * * * *":
        if getattr(env, "SEARCH_INFERENCE_SCOPE", None) != INFERENCE_SCOPE:
            return {"status": "disabled"}
        return await process_index_queue(env, owner_id=default_database.OWNER_ID, limit=1)
    return {"status": "ignored"}
