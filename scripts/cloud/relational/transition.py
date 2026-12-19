"""Emit a whole owner-only PostgreSQL transaction. Never connects to a database.

Switch only after distributing the fenced worker, verifying a current backup
and obtaining a go-ahead for the measured write pause. A rehearsal uses the
identical statements but rolls back, including all grants and the marker.
Retire only after the first new scheduled archive has passed an isolated restore.
"""

from pathlib import Path
import argparse

DIRECTORY = Path(__file__).resolve().parent / "activation"

FENCE = """
set local search_path=nebula_graph,pg_catalog,pg_temp;
set local lock_timeout='1500ms';
set local statement_timeout='15s';
set local timezone='UTC';
-- All requests, including reads and backups, lock this stable table first.
lock table nebula_graph.runtime_receipts in access exclusive mode;
do $fence$
begin
  if current_setting('transaction_isolation')<>'read committed' then
    raise check_violation using message='transition requires read committed'; end if;
  perform pg_advisory_xact_lock(hashtextextended('nebula-write:owner-mvp',0));
end $fence$;
lock table runtime_nodes,runtime_relationships,aggregate_snapshots,write_journal,
  search_source_generation,search_index_queue in share row exclusive mode;
"""

CHECK = """
do $check$
begin
  if to_regclass('nebula_graph.relational_live') is not null
    or pg_database_size(current_database())>=400000000
    or not exists(select from migration_map)
    or exists(select from write_journal)
    or exists(select from search_index_queue where status='leased')
    or not has_table_privilege('nebula_graph_writer','nebula_graph.runtime_nodes','insert')
    or not has_table_privilege('nebula_graph_reader','nebula_graph.runtime_receipts','select')
    or exists(select from v1_manifest() m full join migration_map b using(source_table,source_key)
      where m.source_hash is distinct from b.source_hash or m.reason='wrong_owner')
  then raise check_violation using message='not a current and sealed shadow'; end if;
  if exists (
    with stored as (
      select element_id,reason='link' edge,projected_digest h from migration_map
      where disposition='projected'
    ), live as (
      select p.element_id,false edge,row_digest(to_jsonb(p.*)) h from typed_properties p
      union all select e.element_id,true,row_digest(e.record) from typed_relationships e
    )
    select from stored s full join live l using(element_id,edge)
    where s.h is distinct from l.h
  ) then raise check_violation using message='projection changed after verification'; end if;
end $check$;
"""

SWITCH = """
revoke insert on runtime_nodes,runtime_relationships,aggregate_snapshots from nebula_graph_writer;
create view relational_live with(security_invoker=true) as select 2 as version;
revoke all on relational_live from public,anon,authenticated,service_role,
  nebula_graph_reader,nebula_graph_writer;
"""

# Before retirement check that the exact inverse is known. Never infer a
# grant from the presence of other grants or copy a whole role.
_SHARED_READS = (
    "nodes", "relationships", "runtime_nodes", "runtime_relationships",
    "aggregate_snapshots", "read_nodes", "read_relationships", "base_nodes",
)
_BACKUP_READS = ("import_chunks", "schema_definitions")


def _sql_array(names):
    # Only the fixed simple identifiers above, never external input.
    return "array[" + ",".join("'" + name + "'" for name in names) + "]"


def _check_old_reads(*, retired):
    tables = _SHARED_READS + _BACKUP_READS
    expected = "false" if retired else (
        f"(r='nebula_graph_reader' or t=any({_sql_array(_SHARED_READS)}))"
    )
    return f"""
do $access$
begin
  if exists (select from unnest({_sql_array(tables)}) t
             cross join unnest(array['nebula_graph_reader','nebula_graph_writer']) r
             where has_table_privilege(r,'nebula_graph.'||t,'select') <> {expected}
               or has_any_column_privilege(r,'nebula_graph.'||t,'select') <> {expected})
  then raise check_violation using message='unexpected legacy read privileges'; end if;
end $access$;
"""


RETIRE = """
do $guard$
begin
  if to_regclass('nebula_graph.relational_live') is null
    or to_regclass('nebula_graph.legacy_reads_suspended') is not null
    or exists (select from unnest(array['runtime_nodes','runtime_relationships','aggregate_snapshots']) t
               where has_table_privilege('nebula_graph_writer','nebula_graph.'||t,'insert'))
    or exists (select from unnest(array['input_nodes','input_edges','input_states']) t
               where not has_table_privilege('nebula_graph_writer','nebula_graph.'||t,'insert'))
  then raise check_violation using message='retirement requires active relational store'; end if;
end $guard$;
""" + _check_old_reads(retired=False) + f"""
revoke select on {','.join(_SHARED_READS)} from nebula_graph_reader,nebula_graph_writer;
revoke select on {','.join(_BACKUP_READS)} from nebula_graph_reader;
create view legacy_reads_suspended with(security_invoker=true) as select 1 as version;
revoke all on legacy_reads_suspended from public,anon,authenticated,service_role,
  nebula_graph_reader,nebula_graph_writer;
""" + _check_old_reads(retired=True)


RESUME = f"""
do $reads$
begin
  if to_regclass('nebula_graph.legacy_reads_suspended') is not null then
    grant select on {','.join(_SHARED_READS)} to nebula_graph_reader,nebula_graph_writer;
    grant select on {','.join(_BACKUP_READS)} to nebula_graph_reader;
    drop view legacy_reads_suspended;
  end if;
end $reads$;
""" + _check_old_reads(retired=False)


RESTORE = """
do $guard$
begin
  if to_regclass('nebula_graph.relational_live') is null then
    raise check_violation using message='no active relational store'; end if;
end $guard$;
revoke insert on input_nodes,input_edges,input_states from nebula_graph_writer;
do $restore$
begin
  perform restore_v1_delta();
  if restore_v1_delta()<>0 then
    raise check_violation using message='incomplete reverse replay'; end if;
end $restore$;
grant insert on runtime_nodes,runtime_relationships,aggregate_snapshots to nebula_graph_writer;
drop view relational_live;
"""

VERIFY = """
do $end$
declare active boolean:=to_regclass('nebula_graph.relational_live') is not null;
begin
  if exists (select from unnest(array['input_nodes','input_edges','input_states']) t
      where has_table_privilege('nebula_graph_writer','nebula_graph.'||t,'insert')<>active)
    or exists (select from unnest(array['runtime_nodes','runtime_relationships','aggregate_snapshots']) t
      where has_table_privilege('nebula_graph_writer','nebula_graph.'||t,'insert')=active)
    or not has_table_privilege('nebula_graph_writer','nebula_graph.runtime_receipts','insert')
  then raise check_violation using message='unexpected writer grants'; end if;
  update search_source_generation set generation=generation+1 where owner_id='owner-mvp';
  if not found then raise check_violation using message='no cache generation'; end if;
end $end$;
"""


def script(name):
    sql = (DIRECTORY / (name + ".sql")).read_text(encoding="utf-8")
    start = sql.index("begin;")
    body, trailing = sql[start + len("begin;"):].rsplit("commit;", 1)
    if trailing.strip() or "commit;" in body or "begin;" in body:
        raise ValueError("unexpected transaction boundary")
    return body


def statements(action):
    if action == "restore":
        return FENCE + RESUME + RESTORE + VERIFY
    if action == "retire":
        return FENCE + RETIRE
    if action != "switch":
        raise ValueError("unknown operation")
    grants = "".join(script(name) for name in ("01-reader", "02-writer", "03-index", "04-backup"))
    return FENCE + CHECK + grants + SWITCH + VERIFY


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("switch", "restore", "retire"))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--commit", action="store_true", help="emit COMMIT; default is ROLLBACK")
    group.add_argument("--managed", action="store_true", help="only for an atomic migration runner")
    args = parser.parse_args()
    sql = statements(args.action)
    if not args.managed:
        sql = "begin isolation level read committed;\n" + sql + ("commit;" if args.commit else "rollback;")
    print(sql)
