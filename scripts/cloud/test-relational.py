"""Run synthetic relational contracts in a disposable PostgreSQL 17 database."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import runpy
import secrets
import subprocess
import sys
import time

import pg8000.dbapi as pg

SCHEMAS = Path(__file__).parent / "relational"


@contextmanager
def isolated_postgres(*, search=False, private=False):
    name = f"nebula-relational-{os.getpid()}"
    password = secrets.token_hex(24)

    def docker(*args, check=True):
        return subprocess.run(
            [os.environ.get("NEBULA_DOCKER_CLI", "docker"), *args],
            # Docker Desktop via WSL can drain inherited stdin even for
            # non-interactive commands. Only the restorer may read the archive.
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120, check=check,
            env={**os.environ, "POSTGRES_PASSWORD": password,
                 "WSLENV": os.environ.get("WSLENV", "") + ":POSTGRES_PASSWORD/w"},
        )

    # Real restore checks keep the temporary database in RAM and never log
    # statements, rejected rows or connection arguments to the Docker log.
    volatile = ("--log-driver", "none", "--tmpfs",
                "/var/lib/postgresql/data:rw,nosuid,noexec,size=512m") if private else ()
    quiet = ("-c", "log_min_error_statement=panic", "-c", "log_min_messages=panic",
             "-c", "log_statement=none", "-c", "log_parameter_max_length_on_error=0") if private else ()
    docker("run", "--rm", "-d", "--name", name, "-e", "POSTGRES_PASSWORD",
           "-p", "127.0.0.1::5432", *volatile,
           "public.ecr.aws/supabase/postgres:17.12.0.002" if search else "postgres:17-alpine", *quiet)
    try:
        port = int(docker("port", name, "5432/tcp").stdout.splitlines()[0].rsplit(":", 1)[1])

        def connect():
            db = pg.connect(host="127.0.0.1", port=port, user="postgres", password=password,
                            database="postgres", timeout=12)
            db.autocommit = True
            db.cursor().execute("set search_path to nebula_graph,pg_catalog")
            return db

        for _ in range(80):
            if docker("exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres",
                      check=False).returncode == 0:
                break
            time.sleep(0.25)
        else:
            raise RuntimeError("isolated PostgreSQL readiness failed")
        yield connect
    finally:
        docker("rm", "-f", name)


def competing_update(connect, db):
    # Let a second writer actually block on the same version before the first commits.
    sql = """update record_versions set is_head=false where owner_id='owner-mvp'
             and id='idea-0' and revision=0 and is_head returning id"""
    cur = db.cursor()
    other = connect()
    second = other.cursor()
    second.execute("select pg_backend_pid()")
    pid = second.fetchone()[0]
    cur.execute("begin")
    cur.execute(sql)
    assert cur.fetchone()[0] == "idea-0"
    with ThreadPoolExecutor(1) as pool:
        blocked = pool.submit(second.execute, sql)
        try:
            for _ in range(100):
                cur.execute("select pg_backend_pid()=any(pg_blocking_pids(%s))", (pid,))
                if cur.fetchone()[0]:
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("expected second editor to be waiting for the first")
            cur.execute("""
                insert into record_versions(owner_id,id,kind,family_id,revision,prev_id,status,created_at)
                values ('owner-mvp','idea-1','idea','idea-0',1,'idea-0','draft',now());
                insert into ideas(owner_id,id,title) values ('owner-mvp','idea-1','改訂後');
                commit
            """)
        finally:
            try:
                cur.execute("rollback")
                blocked.result()
            finally:
                other.close()
    assert second.rowcount == 0
    cur.execute("select idea_version_id from reports where owner_id='owner-mvp' and id='report-1'")
    assert cur.fetchone()[0] == "idea-0"


def check_waiting_writer(connect, cur):
    # Block an INSERT after its privilege check, revoke the route, then unblock.
    cur.execute("select element_id,record::text from write_journal where operation='node' limit 1")
    row = cur.fetchone()
    with connect() as writer, ThreadPoolExecutor(1) as pool:
        other = writer.cursor()
        other.execute("begin; set local role nebula_graph_writer")
        other.execute("select pg_backend_pid()")
        pid = other.fetchone()[0]
        cur.execute("begin")
        cur.execute("select pg_advisory_xact_lock(hashtextextended('nebula-write:owner-mvp',0))")
        future = pool.submit(other.execute, "insert into input_nodes values(%s,%s::jsonb)", tuple(row))
        try:
            for _ in range(100):
                cur.execute("select pg_backend_pid()=any(pg_blocking_pids(%s))", (pid,))
                if cur.fetchone()[0]:
                    break
                time.sleep(0.02)
            else:
                raise AssertionError("writer did not reach the cutover lock")
            cur.execute("revoke insert on input_nodes,input_edges,input_states from nebula_graph_writer")
            cur.execute("commit")
        finally:
            cur.execute("rollback")
        try:
            future.result()
        except pg.DatabaseError as exc:
            assert exc.args[0]["C"] == "42501" and "route closed" in exc.args[0]["M"]
        else:
            raise AssertionError("waiting writer slipped through the closed route")
        other.execute("rollback")
        cur.execute("grant insert on input_nodes,input_edges,input_states to nebula_graph_writer")


def check_route_snapshot(connect, cur):
    """A pending REPEATABLE READ must see both the marker and post-flip rows."""
    cur.execute("create table cutover_probe(n int); grant select on cutover_probe to nebula_graph_reader")
    with connect() as reader, ThreadPoolExecutor(1) as pool:
        other = reader.cursor()
        other.execute("select pg_backend_pid()")
        pid = other.fetchone()[0]
        other.execute("set role nebula_graph_reader")
        other.execute("begin isolation level repeatable read read only")
        other.execute("set local statement_timeout='5000ms'")
        cur.execute("begin; lock table nebula_graph.runtime_receipts in access exclusive mode")
        waiting = pool.submit(other.execute, "lock table nebula_graph.runtime_receipts in access share mode")
        try:
            for _ in range(100):
                cur.execute("select pg_backend_pid()=any(pg_blocking_pids(%s))", (pid,))
                if cur.fetchone()[0]:
                    break
                if waiting.done():
                    waiting.result()
                time.sleep(0.02)
            else:
                raise AssertionError("read did not wait for route selection")
            cur.execute("create view relational_live as select 2 as version; insert into cutover_probe values(1)")
            cur.execute("commit")
        finally:
            cur.execute("rollback")
        waiting.result()
        other.execute("""select to_regclass('nebula_graph.relational_live') is not null,
                         (select count(*) from cutover_probe)""")
        assert tuple(other.fetchone()) == (True, 1)
        other.execute("commit")
    cur.execute("drop view relational_live; drop table cutover_probe")


def check_switch(cur):
    build = runpy.run_path(str(SCHEMAS / "transition.py"))["statements"]
    sql = build("switch")
    cur.execute("begin")
    cur.execute("""insert into runtime_receipts(owner_id,idempotency_key,operation,fingerprint,receipt)
                   values ('owner-mvp','late-request','synthetic',repeat('b',64),'{}')""")
    try:
        cur.execute(sql)
    except pg.DatabaseError as exc:
        assert exc.args[0]["C"] == "23514" and "sealed shadow" in exc.args[0]["M"]
    else:
        raise AssertionError("accepted stale migration")
    finally:
        cur.execute("rollback")
    cur.execute("begin")
    cur.execute(sql)
    cur.execute("rollback")
    cur.execute("""select to_regclass('nebula_graph.relational_live') is null,
      has_table_privilege('nebula_graph_writer','runtime_nodes','insert'),
      not has_table_privilege('nebula_graph_writer','input_nodes','insert')""")
    assert all(cur.fetchone())
    cur.execute("begin")
    cur.execute(sql)
    cur.execute("commit")
    cur.execute("""select to_regclass('nebula_graph.relational_live') is not null,
      not has_table_privilege('nebula_graph_writer','runtime_nodes','insert'),
      has_table_privilege('nebula_graph_writer','input_nodes','insert')""")
    assert all(cur.fetchone())


def check_retire(cur):
    build = runpy.run_path(str(SCHEMAS / "transition.py"))["statements"]
    sql = build("retire")
    # A problem can require immediate recovery before reads have been retired.
    cur.execute("begin")
    cur.execute(build("restore"))
    cur.execute("select to_regclass('nebula_graph.relational_live') is null")
    assert cur.fetchone()[0]
    cur.execute("rollback")
    cur.execute("begin")
    try:
        cur.execute("revoke select on import_chunks from nebula_graph_reader")
        cur.execute(sql)
    except pg.DatabaseError as exc:
        assert exc.args[0]["C"] == "23514" and "read privileges" in exc.args[0]["M"]
    else:
        raise AssertionError("accepted unknown legacy grants")
    finally:
        cur.execute("rollback")
    cur.execute("begin")
    cur.execute(sql)
    cur.execute("rollback")
    cur.execute("select has_table_privilege('nebula_graph_reader','read_nodes','select')")
    assert cur.fetchone()[0]
    cur.execute("begin")
    cur.execute(sql)
    cur.execute("commit")
    for role in ("nebula_graph_reader", "nebula_graph_writer"):
        cur.execute("begin")
        cur.execute("set local role " + role)
        try:
            cur.execute("select 1 from read_nodes limit 1")
        except pg.DatabaseError as exc:
            assert exc.args[0]["C"] == "42501"
        else:
            raise AssertionError("legacy read still available")
        finally:
            cur.execute("rollback")


def check_restore(cur):
    build = runpy.run_path(str(SCHEMAS / "transition.py"))["statements"]
    cur.execute("begin")
    cur.execute(build("restore"))
    cur.execute("commit")
    cur.execute("""select to_regclass('nebula_graph.relational_live') is null,
      has_table_privilege('nebula_graph_writer','runtime_nodes','insert'),
      not has_table_privilege('nebula_graph_writer','input_nodes','insert'),
      (select count(*) from runtime_nodes where record->'properties'->>'id' like 'replay-%')>0,
      (select count(*) from write_journal)>0""")
    assert all(cur.fetchone())


def migration_contract(*, search=False):
    pg.paramstyle = "pyformat"
    # A second empty cluster includes the real v1 roles and the v1 intake tables.
    # The first cluster tests sealed table privileges without legacy grants.
    with isolated_postgres(search=search) as connect, connect() as db:
        cur = db.cursor()
        for role in ("anon", "authenticated", "service_role"):
            cur.execute("select 1 from pg_roles where rolname=%s", (role,))
            if not cur.fetchone():
                cur.execute("create role " + role + (" bypassrls" if role == "service_role" else ""))
        for name in ("store", "reader", "runtime", "aggregate", "runtime-integrity"):
            cur.execute((SCHEMAS.parent / f"graph-{name}.sql").read_text(encoding="utf-8"))
        if search:
            cur.execute("grant nebula_graph_reader,nebula_graph_writer to postgres with inherit false, set true")
            for name in ("search", "search-index-queue", "search-source-generation"):
                cur.execute((SCHEMAS.parent / f"graph-{name}.sql").read_text(encoding="utf-8"))
        cur.execute((SCHEMAS.parent / "graph-backup-reader.sql").read_text(encoding="utf-8"))
        check_route_snapshot(connect, cur)
        for path in sorted(SCHEMAS.glob("[0-9]*.sql")):
            cur.execute(path.read_text(encoding="utf-8"))
        for path in sorted((SCHEMAS / "integration").glob("*.sql")):
            cur.execute(path.read_text(encoding="utf-8"))

        cur.execute("""insert into runtime_receipts(owner_id,idempotency_key,operation,fingerprint,receipt)
                     values ('owner-mvp','pre-existing','synthetic',repeat('a',64),'{}')""")
        cur.execute("begin isolation level repeatable read")
        cur.execute("select migrate_v1()")
        cur.execute("commit")
        if search:
            check_switch(cur)
            check_retire(cur)
        else:
            for name in ("01-reader", "02-writer"):
                cur.execute((SCHEMAS / "activation" / f"{name}.sql").read_text(encoding="utf-8"))
        with connect() as stale:
            snapshot = stale.cursor()
            snapshot.execute("begin isolation level repeatable read")
            snapshot.execute("select count(*) from write_journal")
            assert snapshot.fetchone()[0] == 0
            for name in ("idea", "source"):
                runpy.run_path(str(SCHEMAS / "integration" / f"{name}_replay.py"))["check"](connect)
            snapshot.execute("revoke insert on input_nodes,input_edges,input_states from nebula_graph_writer")
            try:
                snapshot.execute("select restore_v1_delta()")
            except pg.DatabaseError as exc:
                assert exc.args[0]["C"] == "23514" and "current committed" in exc.args[0]["M"]
            else:
                raise AssertionError("stale recovery missed the second connection")
            finally:
                snapshot.execute("rollback")
        check_waiting_writer(connect, cur)
        cur.execute("""select count(*) from write_journal""")
        assert cur.fetchone()[0] > 0
        cur.execute("""select count(*) from runtime_nodes where
          record->'properties'->>'id' like 'replay-%'""")
        assert cur.fetchone()[0] == 0
        cur.execute("""select has_table_privilege('nebula_graph_reader','input_nodes','insert'),
            has_table_privilege('nebula_graph_writer','record_versions','update'),
            has_table_privilege('nebula_graph_writer','write_journal','select'),
            has_table_privilege('anon','input_edges','insert')""")
        assert not any(cur.fetchone())
        if search:
            runpy.run_path(str(SCHEMAS / "integration/search_replay.py"))["check"](
                connect, restore=lambda: check_restore(cur)
            )
        else:
            cur.execute((SCHEMAS / "activation/tests/reverse.sql").read_text(encoding="utf-8"))


def compare_source_text(cur):
    from nebula.founder_graph import Source, Status
    from nebula.founder_graph_neo4j_codec import node_properties

    for status in (Status.ACTIVE, Status.ARCHIVED):
        source = Source(id="state-src", owner_id="owner-mvp", title="合成資料", status=status,
                        current_revision_id="state-rev", revision=1)
        p = node_properties(source)
        cur.execute("select source_state_search(%s::jsonb)", (p["payload_json"],))
        assert cur.fetchone()[0] == p["search_text"]


def main():
    sys.path.insert(0, str(SCHEMAS.parents[2] / "backend"))
    with isolated_postgres() as connect, connect() as db:
        cur = db.cursor()
        cur.execute("""
            create role anon; create role authenticated; create role service_role bypassrls;
            create role nebula_graph_reader; create role nebula_graph_writer;
            create schema nebula_graph;
        """)
        for path in sorted(SCHEMAS.glob("[0-9]*.sql")):
            cur.execute(path.read_text(encoding="utf-8"))
        for path in sorted((SCHEMAS / "tests").glob("*.sql")):
            cur.execute(path.read_text(encoding="utf-8"))
        compare_source_text(cur)
        competing_update(connect, db)
    migration_contract(search=os.environ.get("NEBULA_RELATIONAL_SEARCH_TEST") == "1")
    with isolated_postgres(private=True) as connect:
        runpy.run_path(str(SCHEMAS / "integration/backup_replay.py"))["check"](connect)
    print("PostgreSQL 17 relational checks passed")


if __name__ == "__main__":
    main()
