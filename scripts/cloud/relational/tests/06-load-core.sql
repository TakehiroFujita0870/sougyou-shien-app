-- Synthetic old and Markdown layouts. Common payload keys are handled by the caller.
create temporary table core_seed(id text primary key,kind text,v jsonb);
insert into core_seed values
 ('lc-idea','idea','{"title":"案","summary":"","description":"説明","source_text":"原文","tags":["地域"]}'),
 ('lc-idea2','idea','{"title":"案2"}'),
 ('lc-idea3','idea','{"title":"案3"}'),
 ('lc-asset','asset','{"name":"基準","kind":"knowledge","home_category":"criterion","description":"","details":{}}'),
 ('lc-person','person','{"name":"担当","kind":"person","home_category":null,"description":"","details":{},"contact":{"mail":"synthetic"},"private_notes":"非公開"}'),
 ('lc-report','idea_brief_version','{"idea_lineage_root_id":"lc-idea","based_on_idea_id":"lc-idea","origin":null,"change_reason":"initial","research_run_ids":[],"sections":[{"index":2,"content":"旧章 https://example.invalid","facts":[],"claim_ids":["cl"],"evidence_ids":["ev"]},{"index":0,"content":"","owner_decisions":["判断"]}]}'),
 ('lc-report2','idea_brief_version','{"idea_lineage_root_id":"lc-idea2","based_on_idea_id":"lc-idea2","change_reason":"initial","report_markdown":null,"sections":[]}'),
 ('lc-report3','idea_brief_version','{"idea_lineage_root_id":"lc-idea3","based_on_idea_id":"lc-idea3","change_reason":"initial","report_markdown":"# 本文","sections":null}');
update core_seed set v=v || jsonb_build_object('id',id,'owner_id','owner-mvp');
insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at,egress_policy)
  select 'owner-mvp',id,kind,case id when 'lc-report' then 'lc-idea'
    when 'lc-report2' then 'lc-idea2' when 'lc-report3' then 'lc-idea3' else id end,
    case when kind='idea' then 0 else 1 end,
    case when kind<>'idea_brief_version' then 'active' end,now(),
    case when kind='person' then 'local_only' else 'shareable' end from core_seed;
select nebula_graph.load_core(jsonb_agg(jsonb_build_object('owner_id','owner-mvp','id',id,'kind',kind,
  'p',jsonb_build_object('id',id,'owner_id','owner-mvp','revision',1) ||
    case id when 'lc-report' then '{"node_type":null}'::jsonb when 'lc-report2' then '{}'::jsonb
      else jsonb_build_object('node_type',kind) end,
  'labels',case when kind='idea_brief_version' then array['IdeaBriefVersion'] end,'v',v)))
from core_seed;
set constraints all immediate;
set constraints all deferred;
do $$
begin
  if (select body->'sections' from core_payloads where id='lc-report')
      <> (select v->'sections' from core_seed where id='lc-report')
    or (select contact from assets where id='lc-person') <> '{"mail":"synthetic"}'::jsonb
    or (select body->>'home_category' from core_payloads where id='lc-asset') <> 'criterion'
    or (select body->>'report_markdown' from core_payloads where id='lc-report') is not null
    or (select body->'sections' from core_payloads where id='lc-report2') <> '[]'::jsonb
    or (select body->'sections' from core_payloads where id='lc-report3') <> 'null'::jsonb
    or (select body->>'report_markdown' from core_payloads where id='lc-report3') <> '# 本文'
  then raise exception 'core layout mismatch'; end if;
  if exists(select from pg_class t cross join pg_roles r where t.oid='nebula_graph.core_payloads'::regclass
    and r.rolname in ('anon','authenticated','service_role','nebula_graph_reader','nebula_graph_writer')
    and has_table_privilege(r.oid,t.oid,'select'))
    or exists(select from pg_roles r where r.rolname in
      ('anon','authenticated','service_role','nebula_graph_reader','nebula_graph_writer')
      and has_function_privilege(r.oid,'nebula_graph.load_core(jsonb)','execute'))
  then raise exception 'unexpected core load access'; end if;
end $$;
select pg_temp.reject($q$
  select load_core('[{"owner_id":"owner-mvp","id":"bad","kind":"idea",
    "p":{"owner_id":"owner-mvp","id":"bad","node_type":"idea"},
    "v":{"owner_id":"owner-mvp","id":"bad","title":"案","unknown":"値"}}]'::jsonb)
  $q$,'22023');
select pg_temp.reject($q$
  insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at,egress_policy)
    values ('owner-mvp','bad-person','person','bad-person',1,'active',now(),'shareable');
  select load_core('[{"owner_id":"owner-mvp","id":"bad-person","kind":"person",
    "p":{"owner_id":"owner-mvp","id":"bad-person","node_type":"person","revision":1},
    "v":{"owner_id":"owner-mvp","id":"bad-person","kind":"person","name":"非公開",
         "details":{},"contact":{"mail":"synthetic"},"private_notes":""}}]'::jsonb)
  $q$,'23514');
select pg_temp.reject($q$
  select load_core('[{"owner_id":"owner-mvp","id":"no-label","kind":"idea_brief_version",
    "p":{"owner_id":"owner-mvp","id":"no-label","node_type":null},
    "v":{"owner_id":"owner-mvp","id":"no-label"}}]'::jsonb)
  $q$,'22023');
drop table core_seed;
