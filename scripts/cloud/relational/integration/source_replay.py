"""Synthetic Source capture and lifecycle replay using the real write ports."""
from nebula.founder_graph import EgressPolicy, MaterialKind, Provenance, Source, SourceRevision
from nebula.founder_graph_postgres_admin_read import PostgresGraphAdminReadPort
from nebula.founder_graph_postgres_admin_write import PostgresGraphAdminWritePort
from nebula.founder_graph_postgres_capture_write import PostgresCaptureWriteService
from nebula.founder_graph_postgres_relational import RelationalCursor
from nebula.graph_admin_cleanup import retire


def check(connect):
    owner = "owner-mvp"
    provenance = Provenance(actor="nebula_synthetic_fixture",
                            operation="create_synthetic_fixture",
                            rule_version="synthetic-fixture-v1")
    source = Source(id="replay-synthetic-source", owner_id=owner,
                    title="Synthetic lifecycle source", kind=MaterialKind.WEB, revision=1,
                    locator="https://example.org/fixture",
                    current_revision_id="replay-synthetic-revision",
                    egress_policy=EgressPolicy.SHAREABLE, provenance=provenance)
    revision = SourceRevision(id="replay-synthetic-revision", owner_id=owner,
                              source_id=source.id, locator=source.locator, content="Synthetic source content",
                              egress_policy=EgressPolicy.SHAREABLE, provenance=provenance)
    db = connect()
    raw = db.cursor()
    cursor = RelationalCursor(raw)

    def fetch(sql, params):
        cursor.execute(sql, params)
        names = [col[0] for col in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]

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

    def lifecycle(restore, expected, key):
        reader = PostgresGraphAdminReadPort(fetch, owner_id=owner, transaction_cursor=cursor)
        writes = PostgresGraphAdminWritePort(cursor, owner_id=owner, reader=reader)
        return retire(writes, source.id, expected, key, restore=restore)

    def state():
        raw.execute("select status,revision,egress_policy from nebula_graph.record_versions "
                    "where owner_id=%s and id=%s", (owner, source.id))
        return tuple(raw.fetchone())

    try:
        receipt = transaction(lambda: PostgresCaptureWriteService(cursor, owner).capture_source(
            source, revision, idempotency_key="replay-source-capture"))
        assert receipt.target_id == source.id
        archived = transaction(lambda: lifecycle(False, 1, "replay-source-archive"))
        assert archived["revision"] == 2 and state() == ("archived", 2, "shareable")
        replay = transaction(lambda: lifecycle(False, 1, "replay-source-archive"))
        assert replay["replayed"] and state() == ("archived", 2, "shareable")
        restored = transaction(lambda: lifecycle(True, 2, "replay-source-restore"))
        assert restored["revision"] == 3 and state() == ("active", 3, "shareable")
        replay = transaction(lambda: lifecycle(True, 2, "replay-source-restore"))
        assert replay["replayed"] and state() == ("active", 3, "shareable")
        raw.execute("select content from nebula_graph.source_versions where owner_id=%s and id=%s",
                    (owner, revision.id))
        assert raw.fetchone()[0] == revision.content
    finally:
        db.close()
