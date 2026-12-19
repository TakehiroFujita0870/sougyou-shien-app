-- Preserve only observed structural links; typed rows remain authoritative.
select nebula_graph.load_links(jsonb_build_array(
  jsonb_build_object('owner_id','owner-mvp','id','edge-1','kind','ASSERTS_FROM',
    'from_id','rel-1','to_id','idea-0','element_id','old-1','p','{"id":"edge-1","owner_id":"owner-mvp"}'::jsonb),
  jsonb_build_object('owner_id','owner-mvp','id',null,'kind','ASSERTS_TO',
    'from_id','rel-1','to_id','facet-x','element_id','old-2','p','{}'::jsonb),
  jsonb_build_object('owner_id','owner-mvp','id',null,'kind','EVIDENCED_BY',
    'from_id','rel-proof','to_id','ev','element_id','old-3','p','{}'::jsonb),
  jsonb_build_object('owner_id','owner-mvp','id',null,'kind','HAS_SOURCE_REVISION',
    'from_id','src','to_id','sv','element_id','old-4','p','{"owner_id":"owner-mvp"}'::jsonb),
  jsonb_build_object('owner_id','owner-mvp','id',null,'kind','CURRENT_SOURCE_REVISION',
    'from_id','src','to_id','sv2','element_id','old-5','p','{}'::jsonb),
  jsonb_build_object('owner_id','owner-mvp','id',null,'kind','HAS_CHUNK',
    'from_id','sv','to_id','pass','element_id','old-6','p','{}'::jsonb),
  jsonb_build_object('owner_id','owner-mvp','id',null,'kind','EVIDENCE_FROM',
    'from_id','ev','to_id','pass','element_id','old-7','p','{}'::jsonb),
  jsonb_build_object('owner_id','owner-mvp','id',null,'kind','SUPERSEDES',
    'from_id','sv2','to_id','sv','element_id','old-8','p','{}'::jsonb),
  jsonb_build_object('owner_id','owner-mvp','id',null,'kind','BASED_ON',
    'from_id','report-2','to_id','idea-0','element_id','old-9','p','{}'::jsonb),
  jsonb_build_object('owner_id','owner-mvp','id',null,'kind','HAS_REVISION',
    'from_id','idea-0','to_id','report-2','element_id','old-10','p','{}'::jsonb),
  jsonb_build_object('owner_id','owner-mvp','id',null,'kind','HAS_RUN',
    'from_id','campaign-1','to_id','run-1','element_id','old-11','p','{}'::jsonb)
));
set constraints all immediate;
commit;
do $$
begin
  if (select count(*) from link_projection where owner_id='owner-mvp')<>11
    or (select p from link_projection where element_id='old-1')<>'{"id":"edge-1","owner_id":"owner-mvp"}'::jsonb
    or (select p from link_projection where element_id='old-4')<>'{"owner_id":"owner-mvp"}'::jsonb
    or (select p from link_projection where element_id='old-2')<>'{}'::jsonb
    or exists(select from link_projection where kind='ASSERTS_TO' and from_id='rel-proof')
  then raise exception 'link witness mismatch'; end if;
  if has_function_privilege('nebula_graph_reader','nebula_graph.load_links(jsonb)','execute')
    or has_table_privilege('authenticated','nebula_graph.link_projection','select')
  then raise exception 'unexpected link access'; end if;
end $$;
select pg_temp.reject($q$select nebula_graph.load_links('[{"owner_id":"owner-mvp","id":null,
  "kind":"UNKNOWN","from_id":"rel-1","to_id":"idea-0","element_id":"bad","p":{}}]')$q$,'23514');
select pg_temp.reject($q$select nebula_graph.load_links('[{"owner_id":"other","id":null,
  "kind":"ASSERTS_FROM","from_id":"rel-1","to_id":"idea-0","element_id":"bad","p":{}}]')$q$,'23503');
select pg_temp.reject($q$select nebula_graph.load_links('[{"owner_id":"owner-mvp","id":null,
  "kind":"ASSERTS_TO","from_id":"rel-1","to_id":"cl","element_id":"bad","p":{}}]')$q$,'23514');
select pg_temp.reject($q$select nebula_graph.load_links('[{"owner_id":"owner-mvp","id":null,
  "kind":"ASSERTS_FROM","from_id":"rel-1","to_id":"idea-0","element_id":"bad",
  "p":{"owner_id":"other"}}]')$q$,'23514');
select pg_temp.reject($q$select nebula_graph.load_links('[{"owner_id":"owner-mvp","id":null,
  "kind":"ASSERTS_FROM","from_id":"rel-1","to_id":"idea-0","element_id":"bad",
  "p":{"private_notes":"not allowed"}}]')$q$,'23514');
-- New writes may explicitly mark a typed link without a legacy element ID.
select nebula_graph.load_links('[{"owner_id":"owner-mvp","id":null,"kind":"ASSERTS_TO",
  "from_id":"rel-proof","to_id":"cl","element_id":null,"p":{}}]');
set constraints all immediate;
commit;
do $$ begin
  if not exists (select from link_projection where kind='ASSERTS_TO' and from_id='rel-proof'
                 and to_id='cl' and element_id is null and p='{}'::jsonb)
  then raise exception 'new typed link missing'; end if;
end $$;
-- Advancing the source does not make the former current link current again.
update record_versions set is_head=false where owner_id='owner-mvp' and id='sv2';
insert into record_versions(owner_id,id,kind,family_id,revision,prev_id,status,created_at)
  values ('owner-mvp','sv3','source_revision','src',3,'sv2','active',now());
insert into source_versions(owner_id,id,source_id,content,content_hash,retrieved_at)
  values ('owner-mvp','sv3','src','次の版',encode(sha256(convert_to('次の版','UTF8')),'hex'),now());
update sources set current_version_id='sv3' where owner_id='owner-mvp' and id='src';
set constraints all immediate;
do $$ begin
  if exists(select from link_projection where kind='CURRENT_SOURCE_REVISION' and from_id='src')
    or not exists(select from link_witnesses where element_id='old-5')
  then raise exception 'stale current link projected or witness lost'; end if;
end $$;
