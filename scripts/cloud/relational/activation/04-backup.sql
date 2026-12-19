-- The private exporter runs as the existing read-only role. It needs the row
-- correspondence map and the ordered rollback log as well as normal records.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;
create policy owner_backup_map on migration_map for select to nebula_graph_reader
  using(owner_id='owner-mvp');
create policy owner_backup_journal on write_journal for select to nebula_graph_reader
  using(owner_id='owner-mvp');
grant select on migration_map,write_journal to nebula_graph_reader;
commit;
