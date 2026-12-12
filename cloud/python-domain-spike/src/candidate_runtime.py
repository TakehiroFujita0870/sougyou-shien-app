"""Run canonical candidate jobs only after their Brief has been committed."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import re
from typing import Any

import database
from nebula.founder_graph_candidate_job_processor import (
    CandidateManifestConflictError,
    RelationCandidateJobProcessor,
)
from nebula.founder_graph_job_store import FounderGraphJobStore
from nebula.founder_graph_postgres_brief_write import PostgresIdeaBriefStore, PostgresIdeaBriefWriteService
from nebula.founder_graph_postgres_job_store import PostgresFounderGraphJobStore
from nebula.founder_graph_postgres_relation_write import PostgresRelationWriteService
from nebula.relation_candidate_manifest import CandidateManifestValidationError


def _processor(cursor: Any) -> RelationCandidateJobProcessor:
    owner = database.OWNER_ID
    return RelationCandidateJobProcessor(
        jobs=PostgresFounderGraphJobStore(cursor, owner_id=owner),
        writes=PostgresRelationWriteService(cursor, owner),
        brief_store=PostgresIdeaBriefStore(PostgresIdeaBriefWriteService(cursor, owner)),
        worker_id="cloud-brief-save",
    )


async def process_saved_brief(env: Any, receipt: Any, manifest: Mapping[str, Any] | None) -> Any:
    """Return a truthful receipt without making graph failure undo the report.

    The caller MUST have exited the successful Brief transaction first. The
    canonical processor owns validation, quote-free retry payloads, fencing,
    deduplication and bounded retries. No relation interpretation lives here.
    """
    processing = {"state": "unavailable", "error_code": "processing_unavailable"}
    try:
        job_id = FounderGraphJobStore.job_id_for(database.OWNER_ID, receipt.target_id)
        if manifest is not None:
            # Persist only canonical, quote-free candidates before applying
            # them. A later timeout leaves retryable work, not a lost manifest.
            async with database.cursor_transaction(env, write=True) as cursor:
                _processor(cursor).prepare_specific(job_id, raw_manifest=manifest)
        async with database.cursor_transaction(env, write=True) as cursor:
            job = _processor(cursor).process_specific(job_id, raw_manifest=None)
        # Do not report graph success until its separate transaction commits.
        state = getattr(getattr(job, "state", None), "value", getattr(job, "state", None))
        if state in {"pending", "leased", "succeeded", "failed", "superseded"}:
            code = getattr(job, "last_error_code", None)
            if state == "succeeded" or not isinstance(code, str) or not re.fullmatch(
                r"[a-z0-9][a-z0-9:_-]{0,63}", code,
            ):
                code = None
            processing = {"state": state, "error_code": code}
        else:
            processing = {"state": "unavailable", "error_code": "job_unavailable"}
    except CandidateManifestConflictError:
        processing = {"state": "unavailable", "error_code": "candidate_manifest_conflict"}
    except CandidateManifestValidationError:
        processing = {"state": "pending", "error_code": "candidate_manifest_invalid"}
    except Exception:
        # Neither DB exception text nor report/candidate content leaves here.
        # Keep the saved report; do not guess a job state after a failed commit.
        pass
    return replace(receipt, candidate_processing=processing)
