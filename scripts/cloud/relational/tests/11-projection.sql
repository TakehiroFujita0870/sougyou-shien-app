-- Synthetic round trip through the same entry points used by the importer.
create temporary table projection_nodes as
with fixtures(id,kind,rev,prev,extra,labels,outer_fields) as (values
  ('proj-idea','idea',0,null,'{"title":"合成案","tags":["二","一"],"source_text":"https://example.org/a"}'::jsonb,
   '["Idea"]'::jsonb,'{"node_type":"idea"}'::jsonb),
  ('proj-brief-1','idea_brief_version',1,null,
   '{"idea_lineage_root_id":"proj-idea","based_on_idea_id":"proj-idea","change_reason":"初版","report_markdown":"原文\nhttps://example.org/a","sections":[]}'::jsonb,
   '["IdeaBriefVersion","Legacy"]'::jsonb,'{"node_type":null}'::jsonb),
  ('proj-brief-2','idea_brief_version',2,'proj-brief-1',
   '{"idea_lineage_root_id":"proj-idea","based_on_idea_id":"proj-idea","change_reason":"改訂","report_markdown":"次稿","sections":[]}'::jsonb,
   '["Legacy","IdeaBriefVersion"]'::jsonb,'{}'::jsonb)
), payloads as (
  select *,extra||jsonb_build_object('id',id,'owner_id','owner-mvp','revision',rev,
    'supersedes_id',prev,'status','draft','egress_policy','shareable',
    'created_at','2030-01-01T00:00:00.020000+09:00') v from fixtures
)
select id,v,jsonb_build_object('record_type','node','element_id','element-'||id,'labels',labels,
  'properties',outer_fields||jsonb_build_object('id',id,'owner_id','owner-mvp','revision',rev,
    'payload_json',v::text,'status','draft','egress_policy','shareable')) record from payloads;

select load_entities(prepare_nodes((select jsonb_agg(record order by id desc) from projection_nodes)));
set constraints all immediate;
set constraints all deferred;
create temporary table projection_links as
select '{"record_type":"relationship","element_id":"link-proj","type":"SUPERSEDES",
  "start_node_element_id":"element-proj-brief-2","end_node_element_id":"element-proj-brief-1",
  "properties":{"id":null}}'::jsonb record
union all select '{"record_type":"relationship","element_id":"link-proj-absent","type":"SUPERSEDES",
  "start_node_element_id":"element-proj-brief-2","end_node_element_id":"element-proj-brief-1",
  "properties":{}}'::jsonb;
select load_links(prepare_links((select jsonb_agg(record) from projection_links)));
set constraints all immediate;
set constraints all deferred;
do $$ begin
  if exists (select from projection_nodes f left join typed_nodes t on t.id=f.id
    where t.record is null or (t.record->'properties'->>'payload_json')::jsonb is distinct from f.v
      or (t.record #- '{properties,payload_json}') is distinct from (f.record #- '{properties,payload_json}'))
    or exists (select from projection_links f left join typed_relationships t
      on t.element_id=f.record->>'element_id' where t.record is distinct from f.record)
    or (select record->'properties'->'node_type' from typed_nodes where id='proj-brief-1') is distinct from 'null'::jsonb
    or (select record->'properties' ? 'node_type' from typed_nodes where id='proj-brief-2') is not false
  then raise exception 'projection round trip mismatch'; end if;
end $$;
select pg_temp.reject($q$select prepare_links('[{"record_type":"relationship","element_id":"bad",
  "type":"SUPERSEDES","start_node_element_id":"element-proj-brief-2",
  "end_node_element_id":"missing","properties":{}}]')$q$,'23514');
select pg_temp.reject($q$select load_links('[{"owner_id":"owner-mvp","kind":"SUPERSEDES",
  "from_id":"proj-idea","to_id":"proj-brief-1","element_id":"bad-typed","p":{}}]')$q$,'23514');
select pg_temp.reject($q$select prepare_nodes('[{"record_type":"node","element_id":"bad",
  "labels":["Idea"],"properties":{"id":"bad","owner_id":"other","node_type":"idea"}}]')$q$,'23514');
