"""Bounded owner-scoped Postgres fetch port for the MCP read surface.

The supplied callback must use the caller's single repeatable-read transaction.
This adapter does not open, commit, or retain a database connection.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .founder_graph import Asset, Idea, NodeType
from .founder_graph_lifecycle_resolver import decode_asset_lifecycle_record
from .founder_graph_neo4j_idea import decode_persisted_idea
from .founder_graph_neo4j_read import node_view_from_row, parse_node_payload
from .founder_graph_read import (
    GraphReadError,
    GraphReadNotFoundError,
    GraphReadService,
    GraphReadUnavailableError,
    NodeView,
    RelationPathStep,
    SearchPage,
)


_FETCH_FAMILY = """
WITH RECURSIVE target AS (
  SELECT n.element_id, n.record
  FROM (
    SELECT element_id FROM nebula_graph.base_nodes
    WHERE record->'properties'->>'owner_id' = %(owner_id)s
      AND record->'properties'->>'id' = %(node_id)s
    ORDER BY element_id LIMIT 2
  ) t JOIN nebula_graph.read_nodes n USING (element_id)
), family(element_id, record, path, depth) AS (
  SELECT element_id, record, ARRAY[element_id]::text[], 0 FROM target
  UNION ALL
  SELECT next.element_id, next.record, family.path || next.element_id, family.depth + 1
  FROM family
  CROSS JOIN LATERAL (SELECT family.record->'properties' p) current_node
  JOIN nebula_graph.read_nodes next
    ON next.record->'properties'->>'owner_id' = %(owner_id)s
   AND next.record->'properties'->>'node_type' = current_node.p->>'node_type'
   AND (
     next.record->'properties'->>'id' = current_node.p->>'supersedes_id'
     OR next.record->'properties'->>'supersedes_id' = current_node.p->>'id'
   )
  WHERE family.depth < %(max_depth)s
    AND current_node.p->>'node_type' IN ('idea', 'asset', 'person')
    AND NOT next.element_id = ANY(family.path)
)
SELECT family.element_id,
       family.record->'labels' AS labels,
       props.p->>'id' AS id, props.p->>'owner_id' AS owner_id,
       props.p->>'node_type' AS node_type, props.p->>'status' AS status,
       CASE WHEN props.p->>'revision' ~ '^[0-9]{1,9}$' THEN (props.p->>'revision')::integer END AS revision,
       props.p->>'supersedes_id' AS supersedes_id,
       props.p->>'egress_policy' AS egress_policy,
       props.p->>'payload_json' AS payload_json,
       family.depth
FROM family
CROSS JOIN LATERAL (SELECT family.record->'properties' p) props
LIMIT %(row_limit)s
"""
_FETCH_MANY_TARGETS = """
WITH requested(seed_id) AS (
  SELECT DISTINCT input.seed_id
  FROM unnest(%(node_ids)s::text[]) AS input(seed_id)
), targets AS (
  SELECT requested.seed_id, target.element_id
  FROM requested
  CROSS JOIN LATERAL (
    SELECT element_id FROM nebula_graph.base_nodes
    WHERE record->'properties'->>'owner_id' = %(owner_id)s
      AND record->'properties'->>'id' = requested.seed_id
    ORDER BY element_id
    LIMIT %(target_limit)s
  ) target
)
SELECT targets.seed_id, current.element_id,
       current.record->'labels' AS labels,
       props.p->>'id' AS id, props.p->>'owner_id' AS owner_id,
       props.p->>'node_type' AS node_type, props.p->>'status' AS status,
       CASE WHEN props.p->>'revision' ~ '^[0-9]{1,9}$' THEN (props.p->>'revision')::integer END AS revision,
       props.p->>'supersedes_id' AS supersedes_id,
       props.p->>'egress_policy' AS egress_policy,
       props.p->>'payload_json' AS payload_json,
       0 AS depth
FROM targets
JOIN nebula_graph.read_nodes current USING (element_id)
CROSS JOIN LATERAL (SELECT current.record->'properties' p) props
ORDER BY targets.seed_id, current.element_id
"""
_MAX_FAMILY_DEPTH = 128
_MAX_FAMILY_ROWS = 1000
_MAX_FETCH_MANY_IDS = 50
_MAX_FETCH_MANY_TARGETS = 2
_FAMILY_NODE_TYPES = frozenset({NodeType.IDEA.value, NodeType.ASSET.value, NodeType.PERSON.value})
_NOT_FOUND = "node was not found"


def _owner(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("owner_id is required")
    return value.strip()


class PostgresGraphReadPort:
    """One-node fetch implementation for the existing MCP projection boundary."""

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

    @property
    def owner_id(self) -> str:
        return self._owner_id

    def fetch(self, node_id: str, *, owner_id: str) -> NodeView:
        try:
            owner = _owner(owner_id)
        except ValueError:
            raise GraphReadError("owner_id is required") from None
        if owner != self._owner_id:
            raise GraphReadNotFoundError(_NOT_FOUND)
        if not isinstance(node_id, str) or not node_id.strip() or len(node_id) > 200:
            raise GraphReadError("node id must be a non-empty string of at most 200 characters")
        identifier = node_id.strip()
        try:
            rows = tuple(self._fetch_rows(_FETCH_FAMILY, {
                "owner_id": owner,
                "node_id": identifier,
                "max_depth": _MAX_FAMILY_DEPTH,
                "row_limit": _MAX_FAMILY_ROWS + 1,
            }))
        except Exception as error:
            raise GraphReadUnavailableError("Postgres graph read is unavailable") from error
        return self._decode_family(rows, identifier, owner)

    def fetch_many(self, node_ids: Sequence[str], *, owner_id: str) -> dict[str, NodeView]:
        """Fetch up to 50 owner-scoped nodes with the same strict family checks as ``fetch``.

        IDs whose individual family is missing, stale, private, or malformed are
        omitted, matching callers that treat ``fetch`` not-found as a skipped hit.
        Database failures still fail the whole batch as unavailable.
        """
        try:
            owner = _owner(owner_id)
        except ValueError:
            raise GraphReadError("owner_id is required") from None
        if owner != self._owner_id:
            raise GraphReadNotFoundError(_NOT_FOUND)
        if not isinstance(node_ids, Sequence) or isinstance(node_ids, (str, bytes)):
            raise GraphReadError("node_ids must be a bounded sequence")
        if len(node_ids) > _MAX_FETCH_MANY_IDS:
            raise GraphReadError("node_ids exceed the bounded read limit")
        identifiers: list[str] = []
        seen: set[str] = set()
        for node_id in node_ids:
            if not isinstance(node_id, str) or not node_id.strip() or len(node_id) > 200:
                raise GraphReadError("node id must be a non-empty string of at most 200 characters")
            identifier = node_id.strip()
            if identifier not in seen:
                identifiers.append(identifier)
                seen.add(identifier)
        if not identifiers:
            return {}

        try:
            rows = tuple(self._fetch_rows(_FETCH_MANY_TARGETS, {
                "owner_id": owner,
                "node_ids": identifiers,
                "target_limit": _MAX_FETCH_MANY_TARGETS,
            }))
        except Exception as error:
            raise GraphReadUnavailableError("Postgres graph read is unavailable") from error
        if len(rows) > len(identifiers) * _MAX_FETCH_MANY_TARGETS:
            raise GraphReadUnavailableError("Postgres graph read exceeded its batch bound")

        targets: dict[str, list[Mapping[str, Any]]] = {identifier: [] for identifier in identifiers}
        for row in rows:
            if not isinstance(row, Mapping):
                raise GraphReadNotFoundError(_NOT_FOUND)
            seed_id = row.get("seed_id")
            if not isinstance(seed_id, str) or seed_id not in targets:
                raise GraphReadNotFoundError(_NOT_FOUND)
            targets[seed_id].append(row)

        views: dict[str, NodeView] = {}
        for identifier, target_rows in targets.items():
            if not target_rows:
                continue
            if any(row.get("node_type") in _FAMILY_NODE_TYPES for row in target_rows):
                try:
                    views[identifier] = self.fetch(identifier, owner_id=owner)
                except GraphReadNotFoundError:
                    continue
                continue
            try:
                views[identifier] = self._decode_family(tuple(target_rows), identifier, owner)
            except GraphReadNotFoundError:
                continue
        return views

    def _decode_family(self, rows: Sequence[Mapping[str, Any]], identifier: str, owner: str) -> NodeView:
        if len(rows) > _MAX_FAMILY_ROWS:
            raise GraphReadNotFoundError(_NOT_FOUND)
        if not rows or any(not isinstance(row, Mapping) for row in rows):
            raise GraphReadNotFoundError(_NOT_FOUND)

        decoded: dict[str, Any] = {}
        target_row: Mapping[str, Any] | None = None
        for row in rows:
            try:
                payload = parse_node_payload(row)
                self._validate_row(row, payload, owner)
                identity = row.get("id")
                if not isinstance(identity, str) or identity in decoded:
                    raise GraphReadNotFoundError(_NOT_FOUND)
                if identity == identifier:
                    if target_row is not None:
                        raise GraphReadNotFoundError(_NOT_FOUND)
                    target_row = row
                if type(row.get("depth")) is not int or row["depth"] >= _MAX_FAMILY_DEPTH:
                    raise GraphReadNotFoundError(_NOT_FOUND)
                record = self._decode_revision(row, payload, owner)
                if record is not None:
                    decoded[identity] = record
            except GraphReadNotFoundError:
                raise
            except (GraphReadError, KeyError, TypeError, ValueError):
                raise GraphReadNotFoundError(_NOT_FOUND) from None

        if target_row is None:
            raise GraphReadNotFoundError(_NOT_FOUND)
        try:
            view = node_view_from_row(target_row, owner_id=owner, strict=True)
        except GraphReadNotFoundError:
            raise
        except GraphReadError:
            raise GraphReadNotFoundError(_NOT_FOUND) from None
        if view is None:
            raise GraphReadNotFoundError(_NOT_FOUND)
        target = decoded.get(identifier)
        if target_row.get("node_type") == NodeType.PERSON.value:
            # PersonAsset's kind exists only inside payload_json. Classify the
            # connected rows after strict decoding; never prune a real chain in SQL.
            if isinstance(target, Asset):
                if len(decoded) != len(rows):
                    raise GraphReadNotFoundError(_NOT_FOUND)
            elif len(rows) != 1:
                raise GraphReadNotFoundError(_NOT_FOUND)
        if target is not None and not GraphReadService._current_endpoint(target, owner, decoded):
            raise GraphReadNotFoundError(_NOT_FOUND)
        if view.node_type == NodeType.RELATION_ASSERTION.value:
            # This adapter cannot yet validate the assertion's full current
            # shareable projection. Match missing IDs instead of exposing its existence.
            raise GraphReadNotFoundError(_NOT_FOUND)
        return view

    @staticmethod
    def _validate_row(row: Mapping[str, Any], payload: Mapping[str, Any], owner: str) -> None:
        if row.get("owner_id") != owner or payload.get("owner_id") != owner or payload.get("id") != row.get("id"):
            raise GraphReadNotFoundError(_NOT_FOUND)
        for field in ("status", "egress_policy"):
            if field in payload and payload.get(field) != row.get(field):
                raise GraphReadNotFoundError(_NOT_FOUND)
        revision = payload.get("revision")
        legacy_asset = (
            row.get("node_type") in {NodeType.ASSET.value, NodeType.PERSON.value}
            and revision is None and row.get("revision") in {0, 1}
            and row.get("supersedes_id") is None
        )
        if revision is not None and revision != row.get("revision") and not legacy_asset:
            raise GraphReadNotFoundError(_NOT_FOUND)
        if "supersedes_id" in payload and payload.get("supersedes_id") != row.get("supersedes_id"):
            raise GraphReadNotFoundError(_NOT_FOUND)
        if "supersedes_id" not in payload and row.get("supersedes_id") is not None:
            raise GraphReadNotFoundError(_NOT_FOUND)

    @staticmethod
    def _decode_revision(row: Mapping[str, Any], payload: Mapping[str, Any], owner: str) -> Idea | Asset | None:
        kind = row.get("node_type")
        if kind == NodeType.IDEA.value:
            return decode_persisted_idea({
                "id": row.get("id"), "owner_id": row.get("owner_id"),
                "node_type": kind, "revision": row.get("revision"),
                "payload_json": row.get("payload_json"),
            }, owner_id=owner, expected_id=row.get("id"))
        if kind == NodeType.ASSET.value or (
            kind == NodeType.PERSON.value and payload.get("kind") == "person"
        ):
            return decode_asset_lifecycle_record(
                payload, owner_id=owner, expected_id=row.get("id"),
                expected_revision=row.get("revision"),
                expected_supersedes_id=row.get("supersedes_id"),
                allow_legacy_initial_row=True,
            )
        return None

    def search(self, *args: Any, **kwargs: Any) -> SearchPage:
        raise GraphReadUnavailableError("Postgres graph search is not available on this adapter")

    def fetch_idea_brief(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        raise GraphReadUnavailableError("Postgres idea brief fetch is not available on this adapter")

    def fetch_relation_assertion(self, node_id: str, *, owner_id: str) -> RelationPathStep:
        raise GraphReadUnavailableError("Postgres relation assertion fetch is not available on this adapter")

    def facet_region(self, *args: Any, **kwargs: Any) -> tuple[Any, ...]:
        raise GraphReadUnavailableError("Postgres Facet region is not available on this adapter")

    def search_facets(self, *args: Any, **kwargs: Any) -> SearchPage:
        raise GraphReadUnavailableError("Postgres Facet search is not available on this adapter")
