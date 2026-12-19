-- Replace only the lifecycle state of an existing Source. No source content,
-- disclosure policy, provenance, links or version body may be changed here.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;

-- Match the Source fields and order used by node_properties.
create function source_state_search(v jsonb) returns text language sql immutable
set search_path=pg_catalog,nebula_graph,pg_temp as $$
  select left(string_agg(coalesce(v->>k,'None'),' ' order by ord),16000)
  from unnest(array['title','kind','locator','current_revision_id','revision','status','egress_policy'])
    with ordinality f(k,ord) where v ? k
$$;

-- Keep the existing append-only seal for all other rows and changes.
drop trigger append_only on record_versions;
drop trigger append_only on record_shapes;
create function guard_source_state() returns trigger language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp as $$
declare v jsonb;
begin
  if tg_op='UPDATE' and tg_table_name='record_versions' then
    if old.is_head and not new.is_head and
       (to_jsonb(old)-'is_head')=(to_jsonb(new)-'is_head') then return new; end if;
    if old.kind='source' and old.is_head and old.prev_id is null
       and (to_jsonb(old)-array['status','revision'])=(to_jsonb(new)-array['status','revision'])
       and new.revision=old.revision+1
       and ((old.status='active' and new.status='archived')
         or (old.status='archived' and new.status='active'))
    then return new; end if;
  elsif tg_op='UPDATE' and tg_table_name='record_shapes' then
    if old.kind='source'
       and (to_jsonb(old)-array['outer_revision','outer_keys','search_text'])=
           (to_jsonb(new)-array['outer_revision','outer_keys','search_text'])
       and (new.outer_keys @> old.outer_keys and old.outer_keys @> array_remove(new.outer_keys,'search_text'))
    then
      select p.v into v from version_payloads p
        where (p.owner_id,p.id,p.kind)=(new.owner_id,new.id,'source');
      if v is not null and new.outer_revision=(v->>'revision')::integer
         and new.search_text is not distinct from source_state_search(v)
      then return new; end if;
    end if;
  end if;
  raise check_violation using message='invalid source state change';
end $$;
create trigger append_only before update or delete on record_versions
  for each row execute function guard_source_state();
create trigger append_only before update or delete on record_shapes
  for each row execute function guard_source_state();

-- A direct ledger update cannot commit without the matching projection update.
create function check_source_state_projection() returns trigger language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  if new.kind='source' and old.revision is distinct from new.revision and not exists (
    select from record_versions v join record_shapes s using(owner_id,id,kind)
      join version_payloads p using(owner_id,id,kind)
    where (v.owner_id,v.id)=(new.owner_id,new.id)
      and s.outer_revision=v.revision and s.search_text=source_state_search(p.v)
  ) then raise check_violation using message='source state projection is stale'; end if;
  return null;
end $$;
create constraint trigger source_state_projection after update on record_versions
  deferrable initially deferred for each row execute function check_source_state_projection();

create function replace_source_state(p_element text,p_record jsonb) returns void
language plpgsql security invoker set search_path=pg_catalog,nebula_graph,pg_temp as $$
declare shape record_shapes%rowtype; old_record jsonb; actual jsonb;
  old_input jsonb; new_input jsonb; old_p jsonb; new_p jsonb; old_v jsonb; new_v jsonb;
  next_revision integer;
begin
  select * into shape from record_shapes
    where owner_id='owner-mvp' and element_id=p_element and kind='source' for update;
  if not found or jsonb_typeof(p_record) is distinct from 'object'
     or jsonb_typeof(p_record->'properties'->'payload_json') is distinct from 'string'
     or exists(select from jsonb_object_keys(p_record->'properties') k
               where k ~ '^(embedding_|search_embedding($|_))')
  then raise check_violation using message='invalid source identity'; end if;
  select record into old_record from typed_nodes
    where (owner_id,id)=(shape.owner_id,shape.id);
  if old_record is null or (p_record-'properties') is distinct from (old_record-'properties')
  then raise check_violation using message='invalid source envelope'; end if;
  old_input:=prepare_nodes(jsonb_build_array(old_record))->0;
  new_input:=prepare_nodes(jsonb_build_array(p_record))->0;
  old_p:=old_input->'p'; new_p:=new_input->'p';
  old_v:=old_input->'v'; new_v:=new_input->'v';
  if new_input->>'kind' is distinct from 'source'
     or (new_p-array['status','revision','search_text']) is distinct from
        (old_p-array['status','revision','search_text'])
     or (new_v-array['status','revision']) is distinct from (old_v-array['status','revision'])
     or jsonb_typeof(new_v->'revision') is distinct from 'number'
     or (new_v->>'revision') !~ '^[0-9]+$'
     or not coalesce(((old_v->>'status'='active' and new_v->>'status'='archived')
          or (old_v->>'status'='archived' and new_v->>'status'='active')),false)
     or new_p->>'search_text' is distinct from source_state_search(new_v)
  then raise check_violation using message='unrelated source fields changed'; end if;
  next_revision:=(new_v->>'revision')::integer;
  update record_versions set status=new_v->>'status',revision=next_revision
    where (owner_id,id,kind)=(shape.owner_id,shape.id,'source')
      and is_head and revision=(old_v->>'revision')::integer and revision+1=next_revision
      and status=old_v->>'status';
  if not found then raise check_violation using message='stale source revision'; end if;
  update record_shapes set outer_revision=next_revision,
    outer_keys=array(select jsonb_object_keys(new_p) union all
      select 'payload_json' where 'payload_json'=any(shape.outer_keys)),
    search_text=new_p->>'search_text'
    where (owner_id,id)=(shape.owner_id,shape.id);
  select record into actual from typed_nodes where (owner_id,id)=(shape.owner_id,shape.id);
  if actual is null or prepare_nodes(jsonb_build_array(actual))->0 is distinct from new_input
  then raise check_violation using message='source projection mismatch'; end if;
end $$;
revoke all on function source_state_search(jsonb),guard_source_state(),check_source_state_projection(),
  replace_source_state(text,jsonb)
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
commit;
