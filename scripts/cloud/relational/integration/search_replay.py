"""Compare legacy and relational search hydration on Japanese synthetic cases."""
import json
import runpy
from pathlib import Path

from nebula.founder_graph import EgressPolicy, Idea, Source, SourceRevision
from nebula.founder_graph_postgres_capture_write import PostgresCaptureWriteService
from nebula.founder_graph_postgres_relational import RelationalCursor
from nebula.founder_graph_postgres_index import PostgresGraphIndexPort, _INDEX_NODE_IDENTITY
from nebula.founder_graph_postgres_search import (
    PostgresGraphSearchPort, public_search_text, _EXACT_TITLE_CANDIDATES, _SEARCH_CANDIDATES,
)


def check(connect, *, restore):
    fixture = Path(__file__).resolve().parents[2] / "search-feasibility/fixture.json"
    data = json.loads(fixture.read_text(encoding="utf-8"))
    cases = data["cases"] + [
        {"id": "distractor-" + item["id"], "keyword": item["id"],
         "query": item["text"], "text": item["text"]} for item in data["distractors"]
    ]
    assert cases and len({case["id"] for case in cases}) == len(cases)
    owner = "owner-mvp"
    db = connect()
    raw = db.cursor()
    typed = RelationalCursor(raw)

    def transaction(role, action, *, read=False):
        raw.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY" if read else
                    "BEGIN ISOLATION LEVEL READ COMMITTED")
        try:
            raw.execute("SET LOCAL ROLE " + role)
            result = action()
            raw.execute("COMMIT")
            return result
        except BaseException:
            raw.execute("ROLLBACK")
            raise

    def seed(identity, text, policy):
        idea = Idea(id="search-idea-" + identity, owner_id=owner, title=text[:80],
                    description=text, source_text=text, egress_policy=policy)
        source = Source(id="search-source-" + identity, owner_id=owner, title="合成出典 " + identity,
                        current_revision_id="search-revision-" + identity, egress_policy=policy)
        revision = SourceRevision(id=source.current_revision_id, owner_id=owner,
                                  source_id=source.id, content=text, egress_policy=policy)
        transaction("nebula_graph_writer", lambda: PostgresCaptureWriteService(typed, owner).capture_idea(
            idea, source, revision, idempotency_key="search-capture-" + identity))
        return idea.id, source.id, revision.id

    def fetcher(optimized):
        def fetch(sql, params):
            (typed if optimized else raw).execute(sql, params)
            names = [column[0] for column in raw.description]
            return [dict(zip(names, row)) for row in raw.fetchall()]
        return fetch

    def signature(port, identity):
        snapshot, views, allowed = port._hydrate_ids((identity,), owner)
        bodies = {key: public_search_text(views[key]) for key in sorted(allowed)}
        return (
            bodies,
            sorted(node.id for node in snapshot.nodes),
            sorted(snapshot.structural_edges),
            sorted((rel.source_id, rel.target_id, str(rel.type)) for rel in snapshot.relations),
        )

    try:
        ids = {}
        for case in cases:
            ids[case["id"]] = seed(case["id"], case["text"], EgressPolicy.SHAREABLE)
        private, _, _ = seed("private", "非共有の合成資料。日本酒の秘密の記録。", EgressPolicy.LOCAL_ONLY)

        # Deterministic vectors exercise the live SQL boundary without model calls.
        def vector(i):
            return [float(j == i) for j in range(1024)]

        def populate_index():
            raw.execute("select generation from search_source_generation where owner_id=%s", (owner,))
            assert raw.fetchone()[0] > 0
            raw.execute("select node_id from search_index_queue where owner_id=%s", (owner,))
            queue = {r[0] for r in raw.fetchall()}
            assert private not in queue
            index = PostgresGraphIndexPort(typed, fetcher(True), owner_id=owner)
            assert index.prepare_index_document(private).document is None
            for i, case in enumerate(cases):
                idea_id = ids[case["id"]][0]
                assert idea_id in queue
                document = index.prepare_index_document(idea_id).document
                assert document is not None
                index._upsert_document(document, vector(i))

        transaction("nebula_graph_writer", populate_index)

        def exact_rows(fetch, case, **override):
            params = dict(owner_id=owner, title=case["text"][:80], query=case["text"][:80], candidate_limit=51)
            return fetch(_EXACT_TITLE_CANDIDATES, params | override)

        def retired():
            from nebula.founder_graph_postgres_relational_backup import export_snapshot
            fetch = fetcher(True)
            port = PostgresGraphSearchPort(fetch, owner_id=owner)
            for i, case in enumerate(cases):
                key = ids[case["id"]][0]
                params = dict(owner_id=owner, query=case["query"], embedding=json.dumps(vector(i)), seed_limit=50)
                hits = fetch(_SEARCH_CANDIDATES, params)
                assert any(hit["node_id"] == key and hit["semantic_rank"] == 1 for hit in hits)
                assert case["text"] in signature(port, key)[0][key]
                assert all(hit["node_id"] != private for hit in hits)
            case = cases[0]
            matched = exact_rows(fetch, case)
            assert len(matched) == 1 and matched[0]["node_id"] == ids[case["id"]][0]
            assert not exact_rows(fetch, case, owner_id="other")
            assert not exact_rows(fetch, case, title="別の題名")
            assert not exact_rows(fetch, case, title="非共有の合成資料。日本酒の秘密の記録。", query="非共有")
            frames = export_snapshot(fetch, owner_id=owner)
            parse = runpy.run_path(str(Path(__file__).parents[2] / "restore-relational.py"))["parse_snapshot"]
            _, counts = parse(frames.splitlines())
            assert counts["write_journal"] > 0 and counts["ideas"] >= len(cases)

        transaction("nebula_graph_reader", retired, read=True)

        def compare():
            from nebula.founder_graph_postgres_backup import export_snapshot
            assert export_snapshot(fetcher(False), owner_id=owner)
            legacy_fetch, new_fetch = fetcher(False), fetcher(True)
            legacy = PostgresGraphSearchPort(legacy_fetch, owner_id=owner)
            relational = PostgresGraphSearchPort(new_fetch, owner_id=owner)
            for i, case in enumerate(cases):
                idea_id, source_id, revision_id = ids[case["id"]]
                params = dict(owner_id=owner, query=case["query"], embedding=json.dumps(vector(i)), seed_limit=50)
                hits = new_fetch(_SEARCH_CANDIDATES, params)
                assert hits and hits == legacy_fetch(_SEARCH_CANDIDATES, params)
                assert exact_rows(legacy_fetch, case) == exact_rows(new_fetch, case)
                assert any(hit["node_id"] == idea_id and hit["semantic_rank"] == 1 for hit in hits)
                assert all(hit["node_id"] != private for hit in hits)
                # Querying both the Idea and Source covers identity and neighborhood
                # acquisition, including source revisions and content chunks.
                for identity in (idea_id, source_id, revision_id):
                    params = {"owner_id": owner, "node_id": identity}
                    expected = legacy_fetch(_INDEX_NODE_IDENTITY, params)
                    assert len(expected) == 1 and expected == new_fetch(_INDEX_NODE_IDENTITY, params)
                    before, after = signature(legacy, identity), signature(relational, identity)
                    assert before == after and before[0], case["id"]
                    assert identity in before[0], case["id"]
                    if identity == revision_id:
                        assert before[2], case["id"]
                body = signature(relational, idea_id)[0][idea_id]
                assert case["text"] in body, case["id"]
            before, after = signature(legacy, private), signature(relational, private)
            assert before == after and private not in after[0]
            assert not any("秘密の記録" in body for body in after[0].values())

        raw.execute((Path(__file__).parents[1] / "activation/tests/reverse.sql").read_text(encoding="utf-8"))
        restore()
        raw.execute("analyze")
        transaction("nebula_graph_reader", compare, read=True)
    finally:
        db.close()
