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
def isolated_postgres():
    name = f"nebula-relational-{os.getpid()}"
    password = secrets.token_hex(24)

    def docker(*args, check=True):
        return subprocess.run(
            [os.environ.get("NEBULA_DOCKER_CLI", "docker"), *args],
            capture_output=True, text=True, timeout=120, check=check,
            env={**os.environ, "POSTGRES_PASSWORD": password,
                 "WSLENV": os.environ.get("WSLENV", "") + ":POSTGRES_PASSWORD/w"},
        )

    docker("run", "--rm", "-d", "--name", name, "-e", "POSTGRES_PASSWORD",
           "-p", "127.0.0.1::5432", "postgres:17-alpine")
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


def migration_contract():
    pg.paramstyle = "pyformat"
    # A second empty cluster includes the real v1 roles and the v1 intake tables.
    # The first cluster tests sealed table privileges without legacy grants.
    with isolated_postgres() as connect, connect() as db:
        cur = db.cursor()
        cur.execute("create role anon; create role authenticated; create role service_role bypassrls;")
        for name in ("store", "reader", "runtime", "aggregate", "runtime-integrity"):
            cur.execute((SCHEMAS.parent / f"graph-{name}.sql").read_text(encoding="utf-8"))
        for path in sorted(SCHEMAS.glob("[0-9]*.sql")):
            cur.execute(path.read_text(encoding="utf-8"))
        for path in sorted((SCHEMAS / "integration").glob("*.sql")):
            cur.execute(path.read_text(encoding="utf-8"))

        cur.execute("""insert into runtime_receipts(owner_id,idempotency_key,operation,fingerprint,receipt)
                     values ('owner-mvp','pre-existing','synthetic',repeat('a',64),'{}')""")
        cur.execute("begin isolation level repeatable read")
        cur.execute("select migrate_v1()")
        cur.execute("commit")
        for name in ("01-reader", "02-writer"):
            cur.execute((SCHEMAS / "activation" / f"{name}.sql").read_text(encoding="utf-8"))
        for name in ("idea", "source"):
            runpy.run_path(str(SCHEMAS / "integration" / f"{name}_replay.py"))["check"](connect)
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
    migration_contract()
    print("PostgreSQL 17 relational checks passed")


if __name__ == "__main__":
    main()
