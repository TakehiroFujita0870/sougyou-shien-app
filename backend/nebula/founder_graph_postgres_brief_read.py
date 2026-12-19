"""Owner-bound read projection for the current shareable IdeaBrief.

The supplied callback must share the caller's single repeatable-read
transaction across the Idea family, Brief history, and citation reads.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .founder_graph import EgressPolicy, Idea, NodeType
from .founder_graph_lifecycle_resolver import resolve_restored_idea_reference
from .founder_graph_neo4j import Neo4jGraphGateway
from .founder_graph_neo4j_idea import decode_persisted_idea
from .founder_graph_neo4j_idea_brief import _decode_persisted_idea_brief
from .founder_graph_neo4j_read import parse_node_payload
from .founder_graph_postgres_mcp_read import PostgresGraphReadPort
from .founder_graph_postgres_read import PostgresHomeStore
from .founder_graph_read import (
    GraphReadError,
    GraphReadNotFoundError,
    GraphReadService,
    GraphReadUnavailableError,
)
from .founder_graph_write import GraphWriteError
from .idea_brief import SECTION_TITLES
from .idea_brief_read_projection import project_idea_brief_for_read


_BRIEF_ROOT = """
SELECT p->>'idea_lineage_root_id' AS root_id, p->>'egress_policy' AS egress_policy
FROM nebula_graph.read_nodes n CROSS JOIN LATERAL (SELECT n.record->'properties' p) x
WHERE p->>'owner_id' = %(owner_id)s AND p->>'id' = %(brief_id)s
  AND (n.record->'labels') ? 'IdeaBriefVersion'
LIMIT 2
"""
_BRIEF_HISTORY = """
SELECT props.p->>'id' AS id, props.p->>'owner_id' AS owner_id, props.p->>'node_type' AS node_type,
       CASE WHEN props.p->>'revision' ~ '^[0-9]{1,9}$' THEN (props.p->>'revision')::integer END AS revision,
       props.p->>'idea_lineage_root_id' AS idea_lineage_root_id,
       props.p->>'supersedes_id' AS supersedes_id, props.p->>'payload_json' AS payload_json
FROM nebula_graph.read_nodes n
CROSS JOIN LATERAL (SELECT n.record->'properties' AS p) props
WHERE props.p->>'owner_id' = %(owner_id)s
  AND props.p->>'idea_lineage_root_id' = %(root_id)s
  AND (n.record->'labels') ? 'IdeaBriefVersion'
ORDER BY CASE WHEN props.p->>'revision' ~ '^[0-9]{1,9}$' THEN (props.p->>'revision')::integer ELSE -1 END,
         props.p->>'id'
LIMIT %(row_limit)s
"""
_MAX_BRIEF_HISTORY = 500
_NOT_FOUND = "idea brief was not found"


def _owner(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("owner_id is required")
    return value.strip()


class PostgresGraphBriefReadService:
    """Resolve a current Idea and its latest validated Brief in the caller's transaction."""

    def __init__(
        self,
        fetch_rows: Callable[[str, Mapping[str, Any]], Sequence[Mapping[str, Any]]],
        *,
        owner_id: str,
    ) -> None:
        if not callable(fetch_rows):
            raise TypeError("fetch_rows must be callable")
        self._fetch_rows = fetch_rows
        self._owner_id = _owner(owner_id)

    def fetch_idea_brief(self, idea_id: str, *, owner_id: str) -> dict[str, Any]:
        try:
            owner = _owner(owner_id)
        except ValueError:
            raise GraphReadError("owner_id is required") from None
        if owner != self._owner_id:
            raise GraphReadNotFoundError(_NOT_FOUND)
        if not isinstance(idea_id, str) or not idea_id.strip() or len(idea_id) > 200:
            raise GraphReadError("idea_id must be a non-empty string of at most 200 characters")
        identifier = idea_id.strip()

        family_result: list[tuple[Mapping[str, Any], ...]] = []

        def capture_family(sql: str, params: Mapping[str, Any]):
            try:
                rows = tuple(self._fetch_rows(sql, params))
            except Exception as error:
                raise GraphReadUnavailableError("Postgres graph read is unavailable") from error
            if not family_result:
                family_result.append(rows)
            return rows

        try:
            view = PostgresGraphReadPort(capture_family, owner_id=owner).fetch(identifier, owner_id=owner)
        except GraphReadNotFoundError:
            raise GraphReadNotFoundError(_NOT_FOUND) from None
        except GraphReadUnavailableError:
            raise
        except GraphReadError:
            raise GraphReadNotFoundError(_NOT_FOUND) from None
        if view.node_type != NodeType.IDEA.value or view.fields.get("egress_policy") != EgressPolicy.SHAREABLE.value:
            raise GraphReadNotFoundError(_NOT_FOUND)
        if len(family_result) != 1:
            raise GraphReadNotFoundError(_NOT_FOUND)

        ideas = self._decode_idea_family(family_result[0], owner)
        idea = ideas.get(identifier)
        if idea is None or not GraphReadService._current_endpoint(idea, owner, ideas):
            raise GraphReadNotFoundError(_NOT_FOUND)
        chain = GraphReadService._idea_chain(idea, ideas)
        if not chain or chain[-1].id != idea.id:
            raise GraphReadNotFoundError(_NOT_FOUND)
        root_id = chain[0].id

        briefs = self._read_brief_history(owner, root_id)
        if not briefs:
            raise GraphReadNotFoundError(_NOT_FOUND)
        latest = briefs[-1]
        if (
            latest.owner_id != owner
            or latest.idea_lineage_root_id != root_id
            or latest.egress_policy != EgressPolicy.SHAREABLE.value
            or resolve_restored_idea_reference(latest.based_on_idea_id, chain) is not idea
        ):
            raise GraphReadNotFoundError(_NOT_FOUND)
        try:
            return self._project_brief(latest, idea.id, owner)
        except GraphReadUnavailableError:
            raise
        except (TypeError, ValueError):
            raise GraphReadNotFoundError(_NOT_FOUND) from None

    @staticmethod
    def _decode_idea_family(rows: tuple[Mapping[str, Any], ...], owner: str) -> dict[str, Idea]:
        ideas: dict[str, Idea] = {}
        for row in rows:
            try:
                payload = parse_node_payload(row)
                PostgresGraphReadPort._validate_row(row, payload, owner)
                if row.get("node_type") != NodeType.IDEA.value:
                    raise GraphReadNotFoundError(_NOT_FOUND)
                idea = decode_persisted_idea({
                    "id": row.get("id"), "owner_id": row.get("owner_id"),
                    "node_type": row.get("node_type"), "revision": row.get("revision"),
                    "payload_json": row.get("payload_json"),
                }, owner_id=owner, expected_id=row.get("id"))
                if idea.id in ideas:
                    raise GraphReadNotFoundError(_NOT_FOUND)
                ideas[idea.id] = idea
            except GraphReadNotFoundError:
                raise
            except (GraphReadError, KeyError, TypeError, ValueError):
                raise GraphReadNotFoundError(_NOT_FOUND) from None
        return ideas

    def current_for_provenance(self, brief_id: str, *, owner_id: str):
        """Resolve an exact reference only if it is still its lineage's latest version."""
        if owner_id != self._owner_id:
            raise GraphReadNotFoundError(_NOT_FOUND)
        roots = tuple(self._fetch_rows(_BRIEF_ROOT, {"owner_id": owner_id, "brief_id": brief_id}))
        root_id = roots[0].get("root_id") if len(roots) == 1 else None
        # Legacy Briefs only have this policy in their canonical payload.
        if not isinstance(root_id, str) or not root_id.strip() or roots[0].get("egress_policy") not in (None, "shareable"):
            raise GraphReadNotFoundError(_NOT_FOUND)
        history = self._read_brief_history(owner_id, root_id)
        if not history or history[-1].id != brief_id or history[-1].egress_policy != EgressPolicy.SHAREABLE.value:
            raise GraphReadNotFoundError(_NOT_FOUND)
        return history[-1]

    def _read_brief_history(self, owner: str, root_id: str):
        try:
            rows = tuple(self._fetch_rows(_BRIEF_HISTORY, {
                "owner_id": owner, "root_id": root_id, "row_limit": _MAX_BRIEF_HISTORY + 1,
            }))
        except Exception as error:
            raise GraphReadUnavailableError("Postgres graph read is unavailable") from error
        if len(rows) > _MAX_BRIEF_HISTORY or any(not isinstance(row, Mapping) for row in rows):
            raise GraphReadNotFoundError(_NOT_FOUND)
        briefs = []
        try:
            for row in rows:
                briefs.append(_decode_persisted_idea_brief({
                    "id": row.get("id"), "owner_id": row.get("owner_id"),
                    "node_type": row.get("node_type"), "revision": row.get("revision"),
                    "idea_lineage_root_id": row.get("idea_lineage_root_id"),
                    "supersedes_id": row.get("supersedes_id"),
                    "payload_json": row.get("payload_json"),
                }, owner_id=owner, legacy_label_checked=True))
            briefs.sort(key=lambda brief: (brief.revision, brief.id))
            if briefs:
                Neo4jGraphGateway._validate_idea_brief_chain(tuple(briefs), root_id)
        except (GraphWriteError, KeyError, TypeError, ValueError):
            raise GraphReadNotFoundError(_NOT_FOUND) from None
        return tuple(briefs)

    def _project_brief(self, brief, idea_id: str, owner: str) -> dict[str, Any]:
        report_projection = project_idea_brief_for_read(brief.report_markdown, brief.sections)
        evidence_ids = tuple(dict.fromkeys(
            evidence_id for section in brief.sections for evidence_id in section.evidence_ids
        ))
        try:
            citations = PostgresHomeStore(self._fetch_rows).read_citation_records(owner, evidence_ids)
        except Exception as error:
            raise GraphReadUnavailableError("Postgres citation read is unavailable") from error

        brief_citations: list[list[dict[str, str]]] = [[] for _ in SECTION_TITLES]
        sections = []
        for section in brief.sections:
            safe_citations = [
                dict(citations[evidence_id])
                for evidence_id in section.evidence_ids
                if evidence_id in citations
            ]
            brief_citations[section.index] = safe_citations
            sections.append({
                "index": section.index,
                "title": SECTION_TITLES[section.index],
                "content": report_projection.section_contents[section.index],
                "evidence_ids": [item["evidence_id"] for item in safe_citations],
                "citations": safe_citations,
            })
        result = {
            "brief_id": brief.id,
            "idea_id": idea_id,
            "sections": sections,
            "brief_citations": brief_citations,
            "origin": brief.origin,
            "report_markdown": brief.report_markdown,
        }
        if report_projection.metadata is not None:
            result["report_projection"] = report_projection.metadata
        return result
