"""Owner-local projection of explicit saved grounding references."""
from collections import Counter, defaultdict
from hashlib import sha256

PROJECTION_VERSION = "explicit-grounding-v2"


def verified_grounding(payloads, safe_ids, structural, owner, restricted=frozenset()):
    """Project saved references once, without requiring a legacy physical edge.

    Existing contradictory or duplicate physical witnesses invalidate the reference.
    Neutral evidence is a reference only and never a support/contradiction.
    """
    safe = set(safe_ids)
    links = Counter(structural)
    outgoing, incoming = defaultdict(list), defaultdict(list)
    for (start, kind, end), count in links.items():
        outgoing[start, kind].extend([end] * count)
        incoming[end, kind].extend([start] * count)

    def node(identity, kind, *, public=True):
        p = payloads.get(identity, {}) if isinstance(identity, str) else {}
        if (p.get("id") != identity or p.get("node_type") != kind or p.get("owner_id") != owner
            or p.get("status") != "active" or (public and (identity not in safe or p.get("egress_policy") != "shareable"))):
            return None
        return p

    edges = set()
    for eid in safe:
        e = node(eid, "evidence")
        if not e or e.get("polarity") not in {"supports", "contradicts", "neutral"}:
            continue
        cid = e.get("claim_id")
        claim = node(cid, "claim")
        refs = claim.get("evidence_ids", ()) if claim else None
        if (not claim or not isinstance(refs, (list, tuple)) or any(not isinstance(r, str) or not r for r in refs)
            or (refs and eid not in refs)):
            continue
        relation = {"supports": "SUPPORTED_BY", "contradicts": "CONTRADICTED_BY", "neutral": "REFERENCES_EVIDENCE"}[e["polarity"]]
        polarities = ("SUPPORTED_BY", "CONTRADICTED_BY", "REFERENCES_EVIDENCE")
        if any((cid, kind, eid) in restricted for kind in polarities):
            continue
        # A conflicting persisted polarity cannot authorize a projected relation.
        witnesses = [r for r in polarities for _ in range(links[cid, r, eid])]
        if len(witnesses) > 1 or any(r != relation for r in witnesses):
            continue
        rid, kid = e.get("source_revision_id"), e.get("content_chunk_id")
        if not kid and not node(e.get("material_id"), "research_material"):
            continue
        revision = node(rid, "source_revision")
        chunk = node(kid, "content_chunk", public=False) if kid else None
        # Source-grounded evidence must agree with its saved chunk and locator.
        if kid:
            if (eid, "EVIDENCE_FROM", kid) in restricted or (rid, "HAS_CHUNK", kid) in restricted:
                continue
            start, end, digest = e.get("char_start"), e.get("char_end"), e.get("content_hash")
            if (not chunk or not revision or e.get("material_id") is not None or e.get("excerpt") != ""
                or chunk.get("source_revision_id") != rid or type(start) is not int or type(end) is not int
                or start < 0 or end <= start or e.get("locator") != f"chars:{start}-{end}"
                or not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)
                or chunk.get("char_start") != start or chunk.get("char_end") != end
                or chunk.get("text_hash") != digest or not isinstance(chunk.get("text"), str)
                or not chunk["text"] or sha256(chunk["text"].encode()).hexdigest() != digest):
                continue
        physical = outgoing[eid, "EVIDENCE_FROM"]
        allowed = {x for x in (rid, kid) if isinstance(x, str) and x}
        if len(physical) > 1 or any(x not in allowed for x in physical):
            continue
        if kid and incoming[kid, "HAS_CHUNK"] and incoming[kid, "HAS_CHUNK"] != [rid]:
            continue
        if rid:
            if not revision:
                continue
            sid = revision.get("source_id")
            source = node(sid, "source")
            history = incoming[rid, "HAS_SOURCE_REVISION"]
            current = outgoing[sid, "CURRENT_SOURCE_REVISION"] if isinstance(sid, str) else []
            if (not source or source.get("current_revision_id") != rid
                or (sid, "CURRENT_SOURCE_REVISION", rid) in restricted
                or (sid, "HAS_SOURCE_REVISION", rid) in restricted
                or (eid, "EVIDENCE_FROM", rid) in restricted
                or (history and history != [sid]) or (current and current != [rid])):
                continue
            edges.add((eid, "EVIDENCE_FROM", rid, "grounding"))
        edges.add((cid, relation, eid, "grounding"))
    return edges


def compare_grounding_projection(nodes, old_edges, new_edges):
    """Compare projections over the same safe node set without exposing payloads."""
    nodes, old_edges, new_edges = set(nodes), set(old_edges), set(new_edges)

    def isolated(edges):
        return nodes - {n for s, _, t, _ in edges for n in (s, t)}

    before, after = isolated(old_edges), isolated(new_edges)
    return {"version": PROJECTION_VERSION,
            "added_by_category": dict(sorted(Counter(e[3] for e in new_edges - old_edges).items())),
            "removed_by_category": dict(sorted(Counter(e[3] for e in old_edges - new_edges).items())),
            "old_isolated_count": len(before), "new_isolated_count": len(after),
            "newly_connected_count": len(before - after), "newly_isolated_count": len(after - before)}
