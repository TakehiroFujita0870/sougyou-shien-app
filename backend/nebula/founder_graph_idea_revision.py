"""Pure canonical command preparation for immutable Idea revisions."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from hashlib import sha256

from .founder_graph import Idea, NodeType, Provenance, Status
from .founder_graph_write import (
    GraphWriteError,
    GraphWriteNotFoundError,
    RevisionConflictError,
    _NON_CURRENT_IDEA_STATUSES,
    payload_fingerprint,
)


@dataclass(frozen=True, slots=True)
class IdeaRevisionCommand:
    owner_id: str
    idea_id: str
    title: str
    description: str
    expected_revision: int
    idempotency_key: str
    actor: str
    fingerprint: str
    successor_id: str


def prepare_idea_revision(
    owner_id: str,
    *,
    idea_id: str,
    title: str,
    description: str,
    expected_revision: int,
    idempotency_key: str,
    actor: str = "local-owner",
) -> IdeaRevisionCommand:
    """Validate and fingerprint a revision with the historical Neo4j contract."""
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise GraphWriteError("owner_id must be non-empty")
    if not isinstance(idea_id, str) or not idea_id.strip():
        raise GraphWriteError("idea_id must be a non-empty string")
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 200:
        raise GraphWriteError("idea title must contain 1 to 200 characters")
    if not isinstance(description, str) or len(description) > 4000:
        raise GraphWriteError("idea description must contain at most 4000 characters")
    if type(expected_revision) is not int or expected_revision < 0:
        raise GraphWriteError("expected Idea revision must be non-negative")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise GraphWriteError("idempotency_key must be a non-empty string")
    if not isinstance(actor, str) or not actor.strip():
        raise GraphWriteError("actor must be a non-empty string")

    owner_id = owner_id.strip()
    idea_id, title = idea_id.strip(), title.strip()
    idempotency_key, actor = idempotency_key.strip(), actor.strip()
    fingerprint = payload_fingerprint(
        "revise_idea", idea_id, title, description, expected_revision, owner_id,
    )
    successor_id = f"idea_{sha256(f'{owner_id}:revise_idea:{idempotency_key}'.encode()).hexdigest()[:32]}"
    return IdeaRevisionCommand(
        owner_id, idea_id, title, description, expected_revision, idempotency_key,
        actor, fingerprint, successor_id,
    )


def build_idea_revision_successor(current: Idea, command: IdeaRevisionCommand) -> Idea:
    """Create the immutable successor after the adapter resolves the lineage tip."""
    if not isinstance(current, Idea) or current.owner_id != command.owner_id:
        raise GraphWriteNotFoundError("Idea does not exist for the local owner")
    if current.id != command.idea_id or current.revision != command.expected_revision:
        raise RevisionConflictError("Idea changed; reload its current revision")
    if current.status in _NON_CURRENT_IDEA_STATUSES:
        raise GraphWriteNotFoundError("Idea is not available for editing")
    return replace(
        current,
        id=command.successor_id,
        title=command.title,
        description=command.description,
        summary=current.summary if command.description == current.description else "",
        revision=current.revision + 1,
        supersedes_id=current.id,
        created_at=datetime.now(timezone.utc),
        updated_at=None,
        provenance=Provenance(
            actor=command.actor,
            operation="revise_idea",
            target_id=command.successor_id,
            source_id=current.id,
            idempotency_key=command.idempotency_key,
        ),
    )


def prepare_idea_status_transition(
    owner_id: str,
    idea_id: str,
    *,
    expected_revision: int,
    idempotency_key: str,
    actor: str,
    operation: str,
) -> tuple[str, int, str, str, str, Status, str, str]:
    """Normalize an archive/restore command and retain Neo4j's ID contract."""
    if operation not in {"archive_idea", "restore_idea"}:
        raise GraphWriteError("Idea status operation is not allowlisted")
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise GraphWriteError("owner_id must be non-empty")
    if not isinstance(idea_id, str) or not idea_id.strip():
        raise GraphWriteError("idea_id must be a non-empty string")
    if type(expected_revision) is not int or expected_revision < 0:
        raise GraphWriteError("expected Idea revision must be non-negative")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise GraphWriteError("idempotency_key must be a non-empty string")
    if not isinstance(actor, str) or not actor.strip():
        raise GraphWriteError("actor must be a non-empty string")
    owner_id = owner_id.strip()
    idea_id, idempotency_key, actor = idea_id.strip(), idempotency_key.strip(), actor.strip()
    target_status = Status.ARCHIVED if operation == "archive_idea" else Status.ACTIVE
    fingerprint = payload_fingerprint(
        operation, idea_id, expected_revision, target_status.value, owner_id,
    )
    successor_id = f"idea_{sha256(f'{owner_id}:{operation}:{idempotency_key}'.encode()).hexdigest()[:32]}"
    return (
        owner_id, expected_revision, idea_id, idempotency_key, actor,
        target_status, fingerprint, successor_id,
    )


__all__ = [
    "IdeaRevisionCommand",
    "build_idea_revision_successor",
    "prepare_idea_revision",
    "prepare_idea_status_transition",
]
