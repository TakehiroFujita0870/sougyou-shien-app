-- Recovery is an explicit operator-only command in the same transaction as
-- restoring the previous route. Everything written after the cutover is replayed
-- in insertion order. Preexisting owner receipts remain shared between stores.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;
create function restore_v1_delta() returns bigint language plpgsql security invoker
set search_path=pg_catalog,nebula_graph,pg_temp set timezone='UTC' as $$
declare item write_journal%rowtype; prior jsonb; applied bigint:=0;
begin
  if current_setting('transaction_isolation')<>'read committed' then
    raise check_violation using message='recovery requires current committed changes'; end if;
  if has_table_privilege('nebula_graph_writer','nebula_graph.input_nodes','insert')
    or has_table_privilege('nebula_graph_writer','nebula_graph.input_edges','insert')
    or has_table_privilege('nebula_graph_writer','nebula_graph.input_states','insert')
    or not exists(select from migration_map where owner_id='owner-mvp')
  then raise check_violation using message='recovery requires a sealed current store'; end if;
  perform pg_advisory_xact_lock(hashtextextended('nebula-write:owner-mvp',0));
  lock table write_journal,runtime_nodes,runtime_relationships,aggregate_snapshots,runtime_receipts
    in share row exclusive mode;
  if exists (
    select from v1_manifest() a full join migration_map b using(source_table,source_key)
    where a.reason='wrong_owner' or
      (b.owner_id is not null and b.source_hash is distinct from a.source_hash) or
      (b.owner_id is null and a.reason is distinct from 'receipt' and not exists (
        select from write_journal j where j.owner_id='owner-mvp' and j.element_id=a.element_id
          and ((a.source_table='runtime_nodes' and j.operation='node') or
            (a.source_table='runtime_relationships' and j.operation='relationship') or
            (a.source_table='aggregate_snapshots' and j.operation='snapshot'
              and j.snapshot_sequence::text=a.source_key[2]))))
  ) then raise check_violation using message='previous store changed outside the journal'; end if;
  for item in select * from write_journal where owner_id='owner-mvp' order by sequence loop
    if item.operation='node' then
      select record into prior from runtime_nodes where element_id=item.element_id;
    elsif item.operation='relationship' then
      select record into prior from runtime_relationships where element_id=item.element_id;
    else
      select record into prior from aggregate_snapshots
        where (element_id,snapshot_sequence)=(item.element_id,item.snapshot_sequence);
    end if;
    if prior is not null then
      if prior is distinct from item.record then
        raise check_violation using message='journal target conflict'; end if;
      continue;
    end if;
    if item.operation='node' then
      insert into runtime_nodes(element_id,record,created_at)
        values(item.element_id,item.record,item.created_at);
    elsif item.operation='relationship' then
      insert into runtime_relationships(element_id,record,created_at)
        values(item.element_id,item.record,item.created_at);
    else
      insert into aggregate_snapshots(element_id,snapshot_sequence,record,created_at)
        values(item.element_id,item.snapshot_sequence,item.record,item.created_at);
    end if;
    applied:=applied+1;
  end loop;
  return applied;
end $$;
revoke all on function restore_v1_delta() from public,anon,authenticated,service_role,
  nebula_graph_reader,nebula_graph_writer;
commit;
