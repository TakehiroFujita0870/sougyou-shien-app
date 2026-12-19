-- The adapter must distinguish a legacy asset's external zero from an idea's real zero.
create function pg_temp.vnode(k text,id text,ver integer,extras jsonb)
returns jsonb language sql as $$
  select jsonb_build_object('element_id','imported/'||id,'record_type','node',
    'labels',array[initcap(k)],'properties',jsonb_build_object(
      'id',id,'owner_id','owner-mvp','node_type',k,'revision',ver,'egress_policy','local_only',
      'payload_json',(jsonb_build_object('owner_id','owner-mvp','id',id,'status','active',
         'created_at','2026-12-10T09:00:00.002000+09:00','egress_policy','local_only')||extras)::text))
$$;
select pg_temp.reject($q$select prepare_nodes(jsonb_build_array(pg_temp.vnode(
  'asset','conflict-scope',1,'{"revision":1,"egress_policy":"shareable"}')))$q$,'23514');
select pg_temp.reject($q$select prepare_nodes(jsonb_build_array(pg_temp.vnode(
  'idea','other',0,'{"revision":0,"owner_id":"other"}')))$q$,'23514');
select pg_temp.reject($q$select prepare_nodes(jsonb_build_array(pg_temp.vnode(
  'asset','orphan',0,'{"supersedes_id":"unknown"}')))$q$,'23514');
select pg_temp.reject($q$select load_ledger(prepare_nodes(jsonb_build_array(pg_temp.vnode(
  'asset','missing',2,'{"revision":2,"supersedes_id":"unknown"}'))))$q$,'23514');
select pg_temp.reject($q$select load_ledger(prepare_nodes(jsonb_build_array(
  pg_temp.vnode('asset','c-a',2,'{"revision":2,"supersedes_id":"c-b"}'),
  pg_temp.vnode('asset','c-b',3,'{"revision":3,"supersedes_id":"c-a"}'))))$q$,'23514');

select load_ledger(prepare_nodes(jsonb_build_array(
  pg_temp.vnode('asset','a-after',2,'{"revision":2,"supersedes_id":"a-before"}'),
  pg_temp.vnode('idea','i-before',0,'{"revision":0}'),
  pg_temp.vnode('asset','a-before',0,'{}'))));
insert into assets(owner_id,id,name,asset_kind,legacy_revision) values
  ('owner-mvp','a-before','試作','experience',0),('owner-mvp','a-after','試作','experience',null);
insert into ideas(owner_id,id,title) values ('owner-mvp','i-before','合成');
set constraints all immediate;
set constraints all deferred;
do $$ begin
  if not exists(select from record_versions where family_id='a-before' and id='a-after'
      and revision=2 and is_head)
    or not exists(select from record_versions where id='a-before' and revision=1 and not is_head)
    or not exists(select from record_versions where id='i-before' and revision=0)
    or not exists(select from record_shapes where id='a-before'
      and not 'revision'=any(payload_keys) and outer_revision=0)
  then raise exception 'incorrect migrated version'; end if;
end $$;
select load_ledger(prepare_nodes(jsonb_build_array(
  pg_temp.vnode('idea','i-after',1,'{"revision":1,"supersedes_id":"i-before"}'))));
insert into ideas(owner_id,id,title) values ('owner-mvp','i-after','合成更新');
set constraints all immediate;
set constraints all deferred;
select pg_temp.reject($q$select load_ledger(prepare_nodes(jsonb_build_array(
  pg_temp.vnode('idea','i-stale',1,'{"revision":1,"supersedes_id":"i-before"}'))))$q$,'23514');
select pg_temp.reject($q$select load_ledger(prepare_nodes(jsonb_build_array(
  pg_temp.vnode('idea','loop',0,'{"revision":0}'),
  pg_temp.vnode('idea','loop',1,'{"revision":1,"supersedes_id":"loop"}'))))$q$,'23514');
select pg_temp.reject($q$select load_ledger(prepare_nodes(jsonb_build_array(
  pg_temp.vnode('idea','i-after',2,'{"revision":2,"supersedes_id":"i-after"}'))))$q$,'23514');
