"""Exercise real owner-scoped write services against an isolated database."""
from pathlib import Path
import runpy
from datetime import datetime, timedelta, timezone

from nebula.founder_graph import Asset, EgressPolicy, Idea, Source, SourceRevision
from nebula.founder_graph_job_store import JobConflictError
from nebula.idea_brief import IdeaBriefVersion
from nebula.founder_graph_postgres_asset_write import PostgresAssetWriteService
from nebula.founder_graph_postgres_brief_read import _BRIEF_HISTORY
from nebula.founder_graph_postgres_brief_write import PostgresIdeaBriefWriteService
from nebula.founder_graph_postgres_capture_write import PostgresCaptureWriteService
from nebula.founder_graph_postgres_idea_write import PostgresIdeaWriteService
from nebula.founder_graph_postgres_job_store import PostgresFounderGraphJobStore
from nebula.founder_graph_postgres_relational import RelationalCursor


def check(connect):
    owner = "owner-mvp"
    idea = Idea(id="replay-idea", owner_id=owner, title="Synthetic idea",
                summary="Preserved summary", source_text="Synthetic original",
                egress_policy=EgressPolicy.SHAREABLE)
    source = Source(id="replay-idea-source", owner_id=owner, title="Synthetic source",
                    current_revision_id="replay-idea-source-revision",
                    egress_policy=EgressPolicy.SHAREABLE)
    revision = SourceRevision(id=source.current_revision_id, owner_id=owner,
                              source_id=source.id, content="Synthetic source body",
                              egress_policy=EgressPolicy.SHAREABLE)
    asset = Asset(id="replay-asset", owner_id=owner, name="Synthetic asset")
    db = connect()
    raw = db.cursor()
    cursor = RelationalCursor(raw)

    def transaction(action):
        raw.execute("BEGIN ISOLATION LEVEL READ COMMITTED")
        try:
            raw.execute("SET LOCAL ROLE nebula_graph_writer")
            result = action()
            raw.execute("COMMIT")
            return result
        except BaseException:
            raw.execute("ROLLBACK")
            raise

    def revise_idea():
        return PostgresIdeaWriteService(cursor, owner).revise_idea(
            idea_id=idea.id, title="Revised synthetic idea", description=idea.description,
            expected_revision=0, idempotency_key="replay-idea-revise")

    def revise_asset():
        return PostgresAssetWriteService(cursor, owner).revise_asset(
            asset_id=asset.id, name="Revised synthetic asset", description="Changed",
            expected_revision=1, idempotency_key="replay-asset-revise")

    try:
        def capture():
            return PostgresCaptureWriteService(cursor, owner).capture_idea(
                idea, source, revision, idempotency_key="replay-idea-capture")
        assert transaction(capture).target_id == idea.id
        assert transaction(capture).replayed
        changed = transaction(revise_idea)
        assert changed.revision == 1 and transaction(revise_idea).replayed
        def capture_asset():
            return PostgresAssetWriteService(cursor, owner).capture_asset(
                asset, idempotency_key="replay-asset-capture")
        assert transaction(capture_asset).target_id == asset.id
        assert transaction(capture_asset).replayed
        changed_asset = transaction(revise_asset)
        assert changed_asset.revision == 2 and transaction(revise_asset).replayed
        brief = IdeaBriefVersion(owner_id=owner, id="replay-brief",
                                 idea_lineage_root_id=idea.id, based_on_idea_id=changed.target_id,
                                 report_markdown="# Synthetic brief")
        def save_brief():
            return PostgresIdeaBriefWriteService(cursor, owner).save_idea_brief(
                brief, expected_latest_revision=None, idempotency_key="replay-brief-save")
        assert transaction(save_brief).target_id == brief.id
        assert transaction(save_brief).replayed
        def verify_history():
            params = {"owner_id": owner, "root_id": idea.id, "row_limit": 2}
            raw.execute(_BRIEF_HISTORY.replace("nebula_graph.read_nodes", "nebula_graph.typed_nodes"), params)
            expected = raw.fetchall()
            assert len(expected) == 1 and expected[0][0] == brief.id
            assert cursor.execute(_BRIEF_HISTORY, params).fetchall() == expected
            for miss in ({"owner_id": "other"}, {"root_id": "different"}):
                assert not cursor.execute(_BRIEF_HISTORY, params | miss).fetchall()
        transaction(verify_history)
        store = PostgresFounderGraphJobStore(cursor, owner_id=owner)
        job_id = store.job_id_for(owner, brief.id)
        now = datetime.now(timezone.utc) + timedelta(seconds=1)
        candidate = runpy.run_path(str(Path(__file__).parents[2] / "test-postgres-job-store.py"))["candidate_manifest"]
        pending = candidate(brief.id, changed.target_id)
        pending.candidates = ()
        staged = transaction(lambda: store.stage_candidate_manifest(job_id, pending, now=now))
        assert staged.candidate_ids == () and staged.candidate_payload_persisted
        assert transaction(lambda: store.stage_candidate_manifest(job_id, pending, now=now)) == staged
        try:
            transaction(lambda: store.stage_candidate_manifest(job_id, candidate(brief.id, changed.target_id), now=now))
        except JobConflictError:
            pass
        else:
            raise AssertionError("a second candidate list replaced the first")
        lease = transaction(lambda: store.claim_specific(job_id, worker_id="synthetic-worker", now=now))
        assert lease is not None and lease.lease_token
        finished = transaction(lambda: store.complete(job_id, lease.lease_token, now=now + timedelta(seconds=1)))
        again = transaction(lambda: store.complete(job_id, lease.lease_token, now=now + timedelta(seconds=2)))
        assert finished.state == again.state and finished.state.value == "succeeded"
        raw.execute("select id,revision,is_head from nebula_graph.record_versions "
                    "where owner_id=%s and id in (%s,%s,%s,%s)",
                    (owner, idea.id, changed.target_id, asset.id, changed_asset.target_id))
        rows = {identity: (rev, head) for identity, rev, head in raw.fetchall()}
        assert rows[idea.id] == (0, False) and rows[changed.target_id] == (1, True)
        assert rows[asset.id] == (1, False) and rows[changed_asset.target_id] == (2, True)
    finally:
        db.close()
