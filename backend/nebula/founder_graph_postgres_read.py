"""Read-only adapter for the private raw-record Postgres mirror."""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .founder_graph_facet_hierarchy import FacetClassification, FacetNode, FacetTaxonomyRelation, RegionEntity, project_facet_region
from .founder_graph_lifecycle_resolver import decode_asset_lifecycle_record, lifecycle_reference_aliases
from .founder_graph_neo4j_idea import decode_persisted_idea
from .local_graph_view import MAX_NODES
from .local_home import _decode_home_brief_row, read_local_home
from .source_citations import citation_metadata

_HOME = """SELECT p->>'id' id,p->>'owner_id' owner_id,p->>'node_type' node_type,
 p->>'status' status,p->>'payload_json' payload_json
 FROM nebula_graph.read_nodes n CROSS JOIN LATERAL(SELECT n.record->'properties' p)x
 WHERE p->>'owner_id'=%(owner_id)s AND p->>'node_type'=ANY(%(node_types)s) ORDER BY id"""
_BRIEFS = """SELECT p->>'id' id,p->>'owner_id' owner_id,p->>'idea_lineage_root_id' root_id,
 CASE WHEN p->>'revision' ~ '^[0-9]{1,9}$' THEN (p->>'revision')::integer END revision,
 p->>'supersedes_id' supersedes_id,p->>'payload_json' payload_json
 FROM nebula_graph.read_nodes n CROSS JOIN LATERAL(SELECT n.record->'properties' p)x
 WHERE p->>'owner_id'=%(owner_id)s AND (n.record->'labels') ? 'IdeaBriefVersion'
 ORDER BY root_id,revision DESC LIMIT 501"""
_GRAPH_NODES = """SELECT p->>'id' id,p->>'owner_id' owner_id,p->>'node_type' node_type,
 p->>'status' status,p->>'payload_json' payload_json,
 (EXISTS(SELECT 1 FROM nebula_graph.read_relationships r JOIN nebula_graph.read_nodes s ON s.element_id=r.source_element_id
   WHERE r.target_element_id=n.element_id AND r.record->>'type'='SUPERSEDES'
   AND s.record->'properties'->>'owner_id'=%(owner_id)s
   AND s.record->'properties'->>'node_type'='relation_assertion')
  OR (p->>'node_type'=ANY(ARRAY['idea','asset','person']) AND EXISTS(
   SELECT 1 FROM nebula_graph.read_nodes s WHERE s.record->'properties'->>'owner_id'=%(owner_id)s
    AND s.record->'properties'->>'supersedes_id'=p->>'id'))) has_successor
 FROM nebula_graph.read_nodes n CROSS JOIN LATERAL(SELECT n.record->'properties' p)x
 WHERE p->>'owner_id'=%(owner_id)s AND p->>'node_type' IS NOT NULL
 ORDER BY CASE WHEN p->>'node_type'=ANY(%(visible_kinds)s) THEN 0 ELSE 1 END,p->>'id' LIMIT 2501"""
_GRAPH_EDGES = """SELECT a.record->'properties'->>'id' source,b.record->'properties'->>'id' target,
 r.record->>'type' relation,r.record->'properties'->>'owner_id' relation_owner
 FROM nebula_graph.read_relationships r JOIN nebula_graph.read_nodes a ON a.element_id=r.source_element_id
 JOIN nebula_graph.read_nodes b ON b.element_id=r.target_element_id
 WHERE a.record->'properties'->>'owner_id'=%(owner_id)s AND b.record->'properties'->>'owner_id'=%(owner_id)s
 AND a.record->'properties'->>'id'=ANY(%(ids)s) AND b.record->'properties'->>'id'=ANY(%(ids)s)
 ORDER BY source,target,relation LIMIT 1001"""
_CITATIONS = """WITH e AS (SELECT element_id,record->'properties' p FROM nebula_graph.read_nodes
 WHERE (record->'labels') ? 'Evidence' AND record->'properties'->>'owner_id'=%(owner_id)s
 AND record->'properties'->>'id'=ANY(%(evidence_ids)s))
 SELECT e.p->>'id' evidence_id,e.p->>'owner_id' evidence_owner_id,e.p->>'status' evidence_status,
 e.p->>'egress_policy' evidence_egress_policy,e.p->>'payload_json' evidence_payload_json,
 (SELECT count(*) FROM nebula_graph.read_relationships ef WHERE ef.source_element_id=e.element_id
  AND ef.record->>'type'='EVIDENCE_FROM') evidence_edge_count,
 (SELECT count(*) FROM nebula_graph.read_relationships ef JOIN nebula_graph.read_relationships hc
  ON hc.target_element_id=ef.target_element_id JOIN nebula_graph.read_nodes rv
  ON rv.element_id=hc.source_element_id AND (rv.record->'labels') ? 'SourceRevision'
  WHERE ef.source_element_id=e.element_id
  AND ef.record->>'type'='EVIDENCE_FROM' AND hc.record->>'type'='HAS_CHUNK') revision_edge_count,
 (SELECT count(*) FROM nebula_graph.read_relationships ef JOIN nebula_graph.read_relationships hc
  ON hc.target_element_id=ef.target_element_id JOIN nebula_graph.read_nodes rv ON rv.element_id=hc.source_element_id
  JOIN nebula_graph.read_nodes so ON so.record->'properties'->>'id'=rv.record->'properties'->>'source_id'
   AND so.record->'properties'->>'owner_id'=%(owner_id)s AND (so.record->'labels') ? 'Source'
  JOIN nebula_graph.read_relationships sh ON sh.source_element_id=so.element_id AND sh.target_element_id=rv.element_id
   AND sh.record->>'type'='HAS_SOURCE_REVISION'
  WHERE ef.source_element_id=e.element_id AND ef.record->>'type'='EVIDENCE_FROM'
   AND hc.record->>'type'='HAS_CHUNK' AND (rv.record->'labels') ? 'SourceRevision') source_history_edge_count,
 (SELECT count(*) FROM nebula_graph.read_relationships ef JOIN nebula_graph.read_relationships hc
  ON hc.target_element_id=ef.target_element_id JOIN nebula_graph.read_nodes rv ON rv.element_id=hc.source_element_id
  JOIN nebula_graph.read_nodes so ON so.record->'properties'->>'id'=rv.record->'properties'->>'source_id'
   AND so.record->'properties'->>'owner_id'=%(owner_id)s AND (so.record->'labels') ? 'Source'
  JOIN nebula_graph.read_relationships sc ON sc.source_element_id=so.element_id AND sc.target_element_id=rv.element_id
   AND sc.record->>'type'='CURRENT_SOURCE_REVISION'
  WHERE ef.source_element_id=e.element_id AND ef.record->>'type'='EVIDENCE_FROM'
   AND hc.record->>'type'='HAS_CHUNK' AND (rv.record->'labels') ? 'SourceRevision') source_current_edge_count,
 (SELECT count(*) FROM nebula_graph.read_relationships sc JOIN nebula_graph.read_nodes so ON so.element_id=sc.source_element_id
  WHERE sc.record->>'type'='CURRENT_SOURCE_REVISION' AND so.record->'properties'->>'owner_id'=%(owner_id)s
   AND (so.record->'labels') ? 'Source'
   AND so.record->'properties'->>'id' IN (SELECT DISTINCT rv.record->'properties'->>'source_id'
    FROM nebula_graph.read_relationships ef JOIN nebula_graph.read_relationships hc ON hc.target_element_id=ef.target_element_id
    JOIN nebula_graph.read_nodes rv ON rv.element_id=hc.source_element_id
    WHERE ef.source_element_id=e.element_id AND ef.record->>'type'='EVIDENCE_FROM'
     AND hc.record->>'type'='HAS_CHUNK' AND (rv.record->'labels') ? 'SourceRevision')) source_current_edge_total,
 cl.record->'properties'->>'id' claim_id,cl.record->'properties'->>'owner_id' claim_owner_id,
 cl.record->'properties'->>'status' claim_status,cl.record->'properties'->>'payload_json' claim_payload_json,
 COALESCE(x.lineages,'[]'::jsonb) lineages FROM e
 LEFT JOIN nebula_graph.read_nodes cl ON cl.record->'properties'->>'id'=e.p->>'claim_id'
  AND cl.record->'properties'->>'owner_id'=%(owner_id)s AND (cl.record->'labels') ? 'Claim'
 LEFT JOIN LATERAL(SELECT jsonb_agg(DISTINCT jsonb_build_object(
  'chunk_id',cp->>'id','chunk_labels',c.record->'labels','chunk_owner_id',cp->>'owner_id',
  'chunk_status',cp->>'status','chunk_source_revision_id',cp->>'source_revision_id',
  'chunk_payload_json',cp->>'payload_json','revision_id',rp->>'id','revision_owner_id',rp->>'owner_id',
  'revision_status',rp->>'status','revision_payload_json',rp->>'payload_json',
  'source_id',sp->>'id','source_owner_id',sp->>'owner_id','source_status',sp->>'status',
  'source_payload_json',sp->>'payload_json')) lineages FROM nebula_graph.read_relationships ef
 JOIN nebula_graph.read_nodes c ON c.element_id=ef.target_element_id
 CROSS JOIN LATERAL(SELECT c.record->'properties' cp)cx
 JOIN nebula_graph.read_relationships hc ON hc.target_element_id=c.element_id AND hc.record->>'type'='HAS_CHUNK'
 JOIN nebula_graph.read_nodes rv ON rv.element_id=hc.source_element_id AND (rv.record->'labels') ? 'SourceRevision'
 CROSS JOIN LATERAL(SELECT rv.record->'properties' rp)rx
 JOIN nebula_graph.read_nodes so ON so.record->'properties'->>'id'=rp->>'source_id'
  AND so.record->'properties'->>'owner_id'=%(owner_id)s AND (so.record->'labels') ? 'Source'
 CROSS JOIN LATERAL(SELECT so.record->'properties' sp)sx
 JOIN nebula_graph.read_relationships sh ON sh.source_element_id=so.element_id AND sh.target_element_id=rv.element_id
  AND sh.record->>'type'='HAS_SOURCE_REVISION'
 WHERE ef.source_element_id=e.element_id AND ef.record->>'type'='EVIDENCE_FROM')x ON true"""
_FACET_NODES = """SELECT p->>'id' id,p->>'owner_id' owner_id,p->>'node_type' node_type,
 CASE WHEN p->>'revision' ~ '^[0-9]{1,9}$' THEN (p->>'revision')::integer END revision,
 p->>'status' status,p->>'egress_policy' egress_policy,
 p->>'payload_json' payload_json,
 (p->>'node_type'=ANY(ARRAY['idea','asset']) AND EXISTS(
   SELECT 1 FROM nebula_graph.read_nodes s WHERE s.record->'properties'->>'owner_id'=%(owner_id)s
    AND s.record->'properties'->>'supersedes_id'=p->>'id'))
  OR EXISTS(SELECT 1 FROM nebula_graph.read_relationships r JOIN nebula_graph.read_nodes s ON s.element_id=r.source_element_id
   WHERE r.target_element_id=n.element_id AND r.record->>'type'='SUPERSEDES'
    AND s.record->'properties'->>'owner_id'=%(owner_id)s
    AND s.record->'properties'->>'node_type'='relation_assertion') has_successor
 FROM nebula_graph.read_nodes n CROSS JOIN LATERAL(SELECT n.record->'properties' p)x
 WHERE p->>'owner_id'=%(owner_id)s
 AND p->>'node_type'=ANY(ARRAY['facet','idea','asset','relation_assertion'])
 AND (p->>'node_type'=ANY(ARRAY['idea','asset']) OR p->>'status' <> ALL(%(non_current)s)) ORDER BY id"""
_HOME_KINDS = ("idea", "asset", "owner_profile")
_VISIBLE_KINDS = ("idea", "asset", "person", "organization", "owner_profile", "source", "research_material", "decision", "experiment", "instruction_artifact", "facet")
_NON_CURRENT = ("deleted", "archived", "superseded", "retracted", "expired", "cancelled", "revoked")


def _owner(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("owner_id is required")
    return value.strip()


def _rows(fetch_rows, sql, params):
    rows = tuple(fetch_rows(sql, dict(params)))
    if any(not isinstance(row, Mapping) for row in rows):
        raise ValueError("Postgres reader returned an invalid row")
    return rows


def _object(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        value = json.loads(raw) if isinstance(raw, str) else None
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _valid_citation(row: Mapping[str, Any], owner: str) -> dict[str, str] | None:
    e, claim = _object(row.get("evidence_payload_json")), _object(row.get("claim_payload_json"))
    paths = row.get("lineages")
    if isinstance(paths, str):
        try:
            paths = json.loads(paths)
        except ValueError:
            return None
    if (e is None or claim is None or not isinstance(paths, list) or len(paths) != 1
        or not isinstance(paths[0], Mapping) or e.get("id") != row.get("evidence_id")
        or e.get("owner_id") != owner or e.get("status") != "active" or e.get("egress_policy") != "shareable"
        or e.get("material_id") is not None or e.get("excerpt") != ""
        or not all(e.get(k) for k in ("claim_id", "content_chunk_id", "source_revision_id"))
        or row.get("evidence_owner_id") != owner or row.get("evidence_status") != "active"
        or row.get("evidence_egress_policy") != "shareable"
        or any(row.get(k) != 1 for k in ("evidence_edge_count", "revision_edge_count", "source_history_edge_count", "source_current_edge_count", "source_current_edge_total"))
        or claim.get("id") != e.get("claim_id") or claim.get("owner_id") != owner or claim.get("status") != "active"
        or row.get("claim_id") != e.get("claim_id") or row.get("claim_owner_id") != owner or row.get("claim_status") != "active"):
        return None
    p = paths[0]
    c, r, s = (_object(p.get(k)) for k in ("chunk_payload_json", "revision_payload_json", "source_payload_json"))
    revision_id = e.get("source_revision_id")
    labels = p.get("chunk_labels")
    char_start, char_end = e.get("char_start"), e.get("char_end")
    if (c is None or r is None or s is None or p.get("chunk_id") != e.get("content_chunk_id")
        or c.get("id") != e.get("content_chunk_id")
        or not isinstance(labels, (list, tuple)) or "ContentChunk" not in labels
        or p.get("chunk_owner_id") != owner or c.get("owner_id") != owner
        or p.get("chunk_status") != "active" or c.get("status") != "active"
        or c.get("source_revision_id") != revision_id or p.get("chunk_source_revision_id") not in (None, revision_id)
        or p.get("revision_id") != revision_id or r.get("id") != revision_id
        or p.get("revision_owner_id") != owner or r.get("owner_id") != owner
        or p.get("revision_status") != "active" or r.get("status") != "active" or r.get("egress_policy") != "shareable"
        or p.get("source_id") != r.get("source_id") or s.get("id") != r.get("source_id")
        or p.get("source_owner_id") != owner or s.get("owner_id") != owner
        or p.get("source_status") != "active" or s.get("status") != "active"
        or s.get("egress_policy") != "shareable" or s.get("current_revision_id") != revision_id
        or not isinstance(char_start, int) or isinstance(char_start, bool) or char_start < 0
        or not isinstance(char_end, int) or isinstance(char_end, bool) or char_end <= char_start
        or e.get("locator") != f"chars:{char_start}-{char_end}" or e.get("content_hash") != c.get("text_hash")):
        return None
    metadata = citation_metadata(s)
    return {**metadata, "source_id": str(s["id"]), "evidence_id": str(e["id"])} if metadata else None


class PostgresHomeStore:
    def __init__(self, fetch_rows: Callable[[str, Mapping[str, Any]], Sequence[Mapping[str, Any]]]):
        if not callable(fetch_rows):
            raise TypeError("fetch_rows must be callable")
        self._fetch_rows = fetch_rows

    def read_home(self, owner_id: str):
        return _rows(self._fetch_rows, _HOME, {"owner_id": _owner(owner_id), "node_types": list(_HOME_KINDS)})

    def read_briefs(self, owner_id: str):
        return _rows(self._fetch_rows, _BRIEFS, {"owner_id": _owner(owner_id)})

    def _citation_records(self, owner_id: str, evidence_ids: Sequence[str]):
        owner = _owner(owner_id)
        ids = list(dict.fromkeys(x for x in evidence_ids if isinstance(x, str) and x))
        if not ids:
            return {}
        grouped = {}
        for row in _rows(self._fetch_rows, _CITATIONS, {"owner_id": owner, "evidence_ids": ids}):
            grouped.setdefault(str(row.get("evidence_id", "")), []).append(row)
        return {identity: citation for identity, rows in grouped.items() if len(rows) == 1
                and (citation := _valid_citation(rows[0], owner)) is not None}

    def read_citation_records(self, owner_id: str, evidence_ids: Sequence[str]):
        """Return only validated public citation metadata, including stable IDs."""
        return {k: {name: value[name] for name in ("url", "title", "source_id", "evidence_id")}
                for k, value in self._citation_records(owner_id, evidence_ids).items()}

    def read_citations(self, owner_id: str, evidence_ids: Sequence[str]):
        return {k: {name: value[name] for name in ("url", "title")}
                for k, value in self.read_citation_records(owner_id, evidence_ids).items()}


class _HomeRows:
    def __init__(self, nodes, briefs, store):
        self.nodes, self.briefs, self.store = nodes, briefs, store

    def read_home(self, owner_id):
        return self.nodes

    def read_briefs(self, owner_id):
        return self.briefs

    def read_citations(self, owner_id, evidence_ids):
        return self.store.read_citations(owner_id, evidence_ids)


class PostgresGraphViewStore(PostgresHomeStore):
    def read_nodes(self, owner_id: str):
        return _rows(self._fetch_rows, _GRAPH_NODES, {"owner_id": _owner(owner_id), "visible_kinds": list(_VISIBLE_KINDS)})

    def read_edges(self, owner_id: str, ids: Sequence[str]):
        values = sorted(set(x for x in ids if isinstance(x, str) and x))
        return _rows(self._fetch_rows, _GRAPH_EDGES, {"owner_id": _owner(owner_id), "ids": values}) if values else ()

    def read_idea_citations(self, owner_id: str, idea_ids: Sequence[str]):
        owner = _owner(owner_id)
        requested = tuple(idea_ids[:MAX_NODES])
        wanted = set(requested)
        if not wanted:
            return ()
        nodes, briefs = self.read_home(owner), self.read_briefs(owner)
        projection = read_local_home(_HomeRows(nodes, briefs, self), owner_id=owner)
        if projection.get("status") not in {"ready", "empty"}:
            return ()
        projected_ideas = {item["id"]: item for item in projection.get("ideas", ())}
        current = set(projected_ideas) & wanted
        payloads = {row["id"]: payload for row in nodes if row.get("node_type") == "idea"
                    and row.get("owner_id") == owner and (payload := _object(row.get("payload_json"))) is not None}
        latest, ambiguous = {}, set()
        for row in briefs:
            try:
                brief = _decode_home_brief_row(row, owner_id=owner)
            except (TypeError, ValueError, KeyError):
                continue
            root = brief.idea_lineage_root_id
            if root in ambiguous:
                continue
            prior = latest.get(root)
            if prior is None or brief.revision > prior.revision:
                latest[root] = brief
            elif brief.revision == prior.revision and brief.id != prior.id:
                latest.pop(root, None)
                ambiguous.add(root)
        references = {}
        for idea_id in requested:
            if idea_id not in current:
                continue
            identity, seen = idea_id, set()
            for _ in range(32):
                if identity in seen or identity not in payloads:
                    identity = ""
                    break
                seen.add(identity)
                parent = payloads[identity].get("supersedes_id")
                if parent is None:
                    break
                if not isinstance(parent, str):
                    identity = ""
                    break
                identity = parent
            brief, view = latest.get(identity), projected_ideas.get(idea_id)
            if brief is not None and view is not None and view.get("brief_revision") == brief.revision:
                references[idea_id] = tuple(dict.fromkeys(e for sec in brief.sections for e in sec.evidence_ids))
        all_ids = tuple(dict.fromkeys(e for ids in references.values() for e in ids))
        citations = self._citation_records(owner, all_ids)
        return tuple({"idea_id": idea_id, **{k: citations[evidence_id][k] for k in ("source_id", "evidence_id", "url")}}
                     for idea_id, ids in references.items() for evidence_id in ids if evidence_id in citations)

    def read_facet_region(self, owner_id: str, facet_id: str, depth: int):
        from .founder_graph import RelationshipStatus
        from .founder_graph_read import GraphReadNotFoundError

        owner = _owner(owner_id)
        if not isinstance(facet_id, str) or not facet_id.strip() or type(depth) is not int or depth < 0:
            raise ValueError("invalid Facet request")
        rows = _rows(self._fetch_rows, _FACET_NODES, {"owner_id": owner, "non_current": list(_NON_CURRENT)})
        facets, entities, taxonomy, classes = [], [], [], []
        ideas, assets, superseded, evidence_ids = {}, {}, set(), set()
        active = {RelationshipStatus.PROPOSED.value, RelationshipStatus.INFERRED.value, RelationshipStatus.CONFIRMED.value}
        for row in rows:
            identity, kind, payload = row.get("id"), row.get("node_type"), _object(row.get("payload_json"))
            if (row.get("owner_id") != owner or not isinstance(identity, str) or payload is None
                or payload.get("id") != identity or payload.get("owner_id") != owner
                or row.get("egress_policy") != "shareable"):
                continue
            if kind == "idea":
                try:
                    ideas[identity] = decode_persisted_idea({"id": identity, "owner_id": owner,
                        "node_type": "idea", "revision": row.get("revision"),
                        "payload_json": json.dumps(payload, ensure_ascii=False)}, owner_id=owner, expected_id=identity)
                    if row.get("has_successor") is True:
                        superseded.add(identity)
                except (TypeError, ValueError):
                    continue
                continue
            if kind == "relation_assertion" and row.get("has_successor") is True:
                continue
            if kind == "asset":
                try:
                    asset = decode_asset_lifecycle_record(payload, owner_id=owner, expected_id=identity,
                        expected_revision=row.get("revision"))
                    if asset.egress_policy.value != "shareable":
                        continue
                    assets[identity] = asset
                    if row.get("has_successor") is True:
                        continue
                    if asset.status.value in _NON_CURRENT:
                        continue
                except (TypeError, ValueError):
                    continue
            if kind == "facet":
                facets.append(FacetNode(owner, identity, f"{payload.get('namespace', '')}: {payload.get('value', '')}"))
            elif kind == "asset":
                entities.append(RegionEntity(owner, identity, "asset", str(payload.get("name", ""))))
            elif kind == "relation_assertion" and payload.get("status") not in _NON_CURRENT \
                and payload.get("predicate") == "CLASSIFIED_AS" and payload.get("status") in active:
                refs = payload.get("evidence_ids", ())
                if not isinstance(refs, (list, tuple)) or not all(isinstance(x, str) and x for x in refs):
                    continue
                if payload.get("status") != RelationshipStatus.PROPOSED.value and not refs:
                    continue
                evidence_ids.update(refs)
                source, target = payload.get("source_id"), payload.get("target_id")
                if not isinstance(source, str) or not isinstance(target, str):
                    continue
                if payload.get("source_kind") == payload.get("target_kind") == "facet":
                    taxonomy.append(FacetTaxonomyRelation(owner, source, target, payload["status"], tuple(refs)))
                elif payload.get("source_kind") in {"idea", "asset"} and payload.get("target_kind") == "facet":
                    classes.append(FacetClassification(owner, source, target, payload["status"], tuple(refs)))
        aliases = lifecycle_reference_aliases((*ideas.values(), *assets.values()))
        superseded.update(idea.supersedes_id for idea in ideas.values() if idea.supersedes_id)
        entities.extend(RegionEntity(owner, idea.id, "idea", idea.title) for idea in ideas.values()
                        if idea.status.value not in _NON_CURRENT and idea.id not in superseded)
        classes = [FacetClassification(owner, aliases.get(x.entity_id, x.entity_id), x.facet_id, x.status, x.evidence_ids) for x in classes]
        if evidence_ids:
            valid = set(PostgresHomeStore(self._fetch_rows).read_citation_records(owner, sorted(evidence_ids)))
            taxonomy = [x for x in taxonomy if all(e in valid for e in x.evidence_ids)]
            classes = [x for x in classes if all(e in valid for e in x.evidence_ids)]
        if facet_id not in {x.id for x in facets}:
            raise GraphReadNotFoundError("selected Facet was not found")
        return project_facet_region(facets, taxonomy, entities, classes,
            owner_id=owner, root_facet_id=facet_id, max_facet_depth=depth)
