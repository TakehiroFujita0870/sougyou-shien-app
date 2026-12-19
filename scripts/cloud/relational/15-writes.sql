-- Transactional reverse delta for the switchover interval. Not a read source.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;
create table write_journal (
  owner_id text not null check (owner_id='owner-mvp'),
  sequence bigint generated always as identity,
  operation text not null check (operation in ('node','relationship','snapshot')),
  element_id text not null check(length(element_id) between 1 and 512),
  snapshot_sequence bigint, record jsonb not null, created_at timestamptz not null default now(),
  primary key(owner_id,sequence), unique nulls not distinct (owner_id,element_id,snapshot_sequence),
  check((operation='snapshot')=(snapshot_sequence is not null)),
  check(snapshot_sequence>0), check((record->>'element_id'=element_id) is true),
  check((record->'properties'->>'owner_id'=owner_id) is true)
);
select seal_version_table('nebula_graph.write_journal');

-- Only these write-only targets are made insertable. They store no JSON themselves.
create view input_nodes with (security_invoker=true) as
  select null::text element_id,null::jsonb record where false;
create view input_edges with (security_invoker=true) as
  select null::text element_id,null::jsonb record where false;
-- Read only the predecessor number. The current body lives in typed tables.
create view input_states with (security_barrier=true) as
  select element_id,max(snapshot_sequence) snapshot_sequence,null::jsonb record from (
    select element_id,source_key[2]::bigint snapshot_sequence from migration_map
      where owner_id='owner-mvp' and source_table='aggregate_snapshots'
    union all
    select element_id,snapshot_sequence from write_journal
      where owner_id='owner-mvp' and operation='snapshot'
  ) s group by element_id;

create function write_input() returns trigger
language plpgsql security definer set search_path=pg_catalog,nebula_graph,pg_temp as $$
declare
  p jsonb:=new.record->'properties'; owner constant text:='owner-mvp';
  batch jsonb; actual jsonb; seq bigint; op text; expected text; label text; identity_text text;
begin
  if tg_table_schema<>'nebula_graph' or tg_op<>'INSERT'
    or current_setting('transaction_isolation')<>'read committed'
    or nullif(new.element_id,'') is null or new.element_id is distinct from new.record->>'element_id'
    or p->>'owner_id' is distinct from owner or nullif(p->>'id','') is null
    or jsonb_typeof(p->'id') is distinct from 'string'
  then raise check_violation using message='invalid write identity or isolation'; end if;
  perform pg_advisory_xact_lock(hashtextextended('nebula-write:owner-mvp',0));
  -- A statement may have checked INSERT before waiting on a cutover lock.
  if not has_table_privilege('nebula_graph_writer',tg_relid,'insert') then
    raise insufficient_privilege using message='writer route closed'; end if;
  op:=case tg_table_name when 'input_nodes' then 'node' when 'input_edges' then 'relationship'
    when 'input_states' then 'snapshot' end;
  if op<>'snapshot' then
    identity_text:=p->>'id';
    if op='relationship' then
      if identity_text<>new.element_id then
        raise check_violation using message='mismatched relationship identity'; end if;
      select (new.record->>'type')||':'||a.id||':'||b.id into strict identity_text
        from record_shapes a join record_shapes b using(owner_id)
        where a.owner_id=owner and a.element_id=new.record->>'start_node_element_id'
          and b.element_id=new.record->>'end_node_element_id';
    end if;
    expected:='runtime-'||op||':'||encode(sha256(convert_to(owner,'UTF8')||
      decode('00','hex')||convert_to(identity_text,'UTF8')),'hex');
    if new.element_id is distinct from expected or new.record->>'record_type' is distinct from op
    then raise check_violation using message='invalid runtime identity'; end if;
  end if;
  if op='node' then
    if exists(select from record_shapes where owner_id=owner and (id=p->>'id' or element_id=new.element_id))
      or exists(select from operation_shapes where owner_id=owner and (id=p->>'id' or element_id=new.element_id))
      or exists(select from cleanup_receipts where owner_id=owner and (id=p->>'id' or element_id=new.element_id))
      or exists(select from jsonb_object_keys(p) k where k~'^(embedding_|search_embedding($|_))')
      or new.record-array['element_id','record_type','properties','labels']<>'{}'::jsonb
    then raise check_violation using message='ambiguous runtime record'; end if;
    batch:=prepare_nodes(jsonb_build_array(new.record));
    perform load_entities(batch);
    select to_jsonb(t.*) into strict actual from typed_properties t
      where t.owner_id=owner and t.element_id=new.element_id;
    if actual is distinct from batch->0 then
      raise check_violation using message='runtime inverse mismatch'; end if;
  elsif op='relationship' then
    if exists(select from link_witnesses where owner_id=owner and property_id=p->>'id')
    then raise check_violation using message='duplicate relation identity'; end if;
    perform load_links(prepare_links(jsonb_build_array(new.record)));
    select t.record into strict actual from typed_relationships t
      where t.owner_id=owner and t.element_id=new.element_id;
    if actual is distinct from new.record then
      raise check_violation using message='runtime link mismatch'; end if;
  elsif op='snapshot' then
    select coalesce(max(snapshot_sequence),0)+1 into seq from input_states where element_id=new.element_id;
    if seq is distinct from new.snapshot_sequence then
      raise check_violation using message='conflicting state revision'; end if;
    select kind into strict label from typed_nodes
      where owner_id=owner and element_id=new.element_id and id=p->>'id';
    if label='FounderGraphJob' then
      perform replace_job_state(new.element_id,new.record);
    elsif label='source' then
      perform replace_source_state(new.element_id,new.record);
    else raise check_violation using message='unsupported state change'; end if;
  else raise check_violation using message='unknown destination';
  end if;
  insert into write_journal(owner_id,operation,element_id,snapshot_sequence,record)
    values(owner,op,new.element_id,seq,new.record);
  return new;
end $$;
revoke all on function write_input()
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
create trigger apply_node instead of insert on input_nodes for each row execute function write_input();
create trigger apply_edge instead of insert on input_edges for each row execute function write_input();
create trigger apply_state instead of insert on input_states for each row execute function write_input();
revoke all on input_nodes,input_edges,input_states
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
commit;
