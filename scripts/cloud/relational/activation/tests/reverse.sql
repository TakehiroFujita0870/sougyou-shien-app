-- The previous destination must be byte-equivalent on replay. No production data.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;
do $$ begin
  perform restore_v1_delta();
  raise exception 'unsealed rollback was accepted';
exception when check_violation then null; end $$;
revoke insert on input_nodes,input_edges,input_states from nebula_graph_writer;
do $$ begin
  begin
    insert into runtime_nodes(element_id,record)
      select element_id,record||'{"unexpected":true}'::jsonb from write_journal
      where operation='node' order by sequence desc limit 1;
    perform restore_v1_delta();
    raise exception 'rollback overwrote conflicting source data';
  exception when check_violation then null; end;
  if exists(select from runtime_nodes where record->'properties'->>'id' like 'replay-%')
    then raise exception 'partial replay escaped a failed transaction'; end if;
  if restore_v1_delta()<>(select count(*) from write_journal)
    or restore_v1_delta()<>0 then raise exception 'wrong rollback count'; end if;
  if exists(
    select from typed_nodes t full join read_nodes n using(element_id)
    where prepare_nodes(jsonb_build_array(t.record)) is distinct from
          prepare_nodes(jsonb_build_array(n.record)))
    or exists(select from typed_relationships t full join read_relationships r using(element_id)
              where t.record is distinct from r.record)
  then raise exception 'replayed contents differ'; end if;
end $$;
commit;
