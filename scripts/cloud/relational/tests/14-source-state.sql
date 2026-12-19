-- Source lifecycle changes preserve the complete typed projection.
create function pg_temp.source_record(id text,kind text,v jsonb) returns jsonb
language sql as $$
 select jsonb_build_object('record_type','node','element_id','element-'||id,
   'labels',jsonb_build_array(kind),'properties',jsonb_build_object(
     'id',id,'owner_id','owner-mvp','node_type',kind,'revision',v->'revision',
     'status',v->'status','egress_policy',v->'egress_policy','payload_json',v::text)
   || case when kind='source' then jsonb_build_object('current_revision_id',v->'current_revision_id',
       'search_text',source_state_search(v)) else jsonb_build_object('source_id',v->'source_id') end)
$$;
create temporary table state_seed as
with common as (select jsonb_build_object('owner_id','owner-mvp','status','active',
  'egress_policy','local_only','created_at','2030-01-01T00:00:00Z') v)
select pg_temp.source_record('state-src','source',v||jsonb_build_object(
  'id','state-src','title','合成資料','kind','note','locator',null,
  'current_revision_id','state-rev','revision',0)) record from common
union all
select pg_temp.source_record('state-rev','source_revision',v||jsonb_build_object(
  'id','state-rev','source_id','state-src','revision',1,'supersedes_id',null,
  'content','本文','locator',null,'retrieved_at','2030-01-01T00:00:00Z',
  'content_hash',encode(sha256(convert_to('本文','UTF8')),'hex'))) from common;
select load_entities(prepare_nodes((select jsonb_agg(record) from state_seed)));
set constraints all immediate;
set constraints all deferred;

create function pg_temp.source_transition(st text,rev integer) returns jsonb
language sql as $$
 with old as (select record r from typed_nodes where owner_id='owner-mvp' and id='state-src'),
 body as (select r,(r->'properties'->>'payload_json')::jsonb ||
   jsonb_build_object('status',st,'revision',rev) v from old)
 select jsonb_set(r,'{properties}',(r->'properties')||jsonb_build_object(
   'status',st,'revision',rev,'search_text',source_state_search(v),'payload_json',v::text))
 from body
$$;
select pg_temp.reject($q$select replace_source_state('element-state-src',
  jsonb_set(pg_temp.source_transition('archived',1),'{properties,owner_id}','"other"'))$q$,'23514');
select pg_temp.reject($q$select replace_source_state('element-state-src',
  jsonb_set(pg_temp.source_transition('archived',1),'{properties,search_text}','"leak"'))$q$,'23514');
select pg_temp.reject($q$select replace_source_state('element-state-src',
  pg_temp.source_transition('archived',2))$q$,'23514');
select pg_temp.reject($q$select replace_source_state('element-state-src',
  jsonb_set(pg_temp.source_transition('archived',1),'{properties,payload_json}',
    to_jsonb((((pg_temp.source_transition('archived',1)->'properties'->>'payload_json')::jsonb
      || '{"title":"改ざん"}'::jsonb)::text))))$q$,'23514');
select replace_source_state('element-state-src',pg_temp.source_transition('archived',1));
set constraints all immediate;
set constraints all deferred;
do $$ begin
 if not exists(select from record_versions where id='state-src' and revision=1 and status='archived'
   and egress_policy='local_only') or not exists(select from source_versions
   where id='state-rev' and content='本文') then raise exception 'archive mismatch'; end if;
end $$;
select pg_temp.reject($q$select replace_source_state('element-state-src',
  pg_temp.source_transition('archived',2))$q$,'23514');
select pg_temp.reject($q$select replace_source_state('missing',
  pg_temp.source_transition('archived',2))$q$,'23514');
select pg_temp.reject($q$select replace_source_state('element-state-rev',
  pg_temp.source_transition('active',2))$q$,'23514');
select pg_temp.reject($q$select replace_source_state('element-state-src',
  jsonb_set(pg_temp.source_transition('active',2),'{properties,egress_policy}','"shareable"'))$q$,'23514');
select replace_source_state('element-state-src',pg_temp.source_transition('active',2));
set constraints all immediate;
set constraints all deferred;
do $$ begin
 if not exists(select from record_versions where id='state-src' and revision=2 and status='active')
   or has_function_privilege('nebula_graph_writer','nebula_graph.replace_source_state(text,jsonb)','execute')
 then raise exception 'restore or permission mismatch'; end if;
end $$;
select pg_temp.reject($q$update record_versions set egress_policy='shareable'
  where id='state-src'$q$,'23514');
select pg_temp.reject($q$update record_shapes set search_text='leak'
  where id='state-src'$q$,'23514');
-- The ledger cannot be changed without updating its corresponding shape.
select pg_temp.reject($q$update record_versions set status='archived',revision=3
  where id='state-src'$q$,'23514');
drop function pg_temp.source_transition(text,integer);
drop table state_seed;
