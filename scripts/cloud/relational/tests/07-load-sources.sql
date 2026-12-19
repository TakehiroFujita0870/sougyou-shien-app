-- Synthetic source payload round trip, including null, absent and empty values.
create temporary table source_seed(id text primary key,kind text,v jsonb);
insert into source_seed values
 ('load-src','source','{"title":"資料","kind":"document","locator":null,"current_revision_id":"load-sv"}'),
 ('load-sv','source_revision','{"source_id":"load-src","content":"引用本文","locator":null,"retrieved_at":"2026-01-01T00:00:00Z"}'),
 ('load-p','content_chunk','{"source_revision_id":"load-sv","ordinal":0,"char_start":0,"char_end":2,"text":"引用","content_locator":null,"provenance_id":"prov"}'),
 ('load-p2','content_chunk','{"source_revision_id":"load-sv","ordinal":1,"char_start":2,"char_end":4,"text":"本文","content_locator":"file:part"}'),
 ('load-c','claim','{"text":"主張","claim_type":"fact","classification":"fact","confidence":0.8,"evidence_ids":[]}'),
 ('load-e','evidence','{"claim_id":"load-c","source_revision_id":"load-sv","content_chunk_id":"load-p","material_id":null,"excerpt":"","locator":"chars:0-2","polarity":"supports","confidence":0.7,"char_start":0,"char_end":2}'),
 ('load-old','evidence','{"claim_id":null,"source_revision_id":"load-sv","content_chunk_id":"load-p","excerpt":"","locator":null,"polarity":"neutral","confidence":0.5,"char_start":null,"char_end":null}'),
 ('load-f','facet','{"namespace":"地域","value":"福島","normalized_value":"福島","provenance_id":"prov"}');
update source_seed set v=v || jsonb_build_object('id',id,'owner_id','owner-mvp');
update source_seed set v=v || jsonb_build_object('content_hash',encode(sha256(convert_to('引用本文','UTF8')),'hex'))
  where id='load-sv';
update source_seed set v=v || jsonb_build_object('text_hash',encode(sha256(convert_to('引用','UTF8')),'hex'))
  where id='load-p';
update source_seed set v=v || jsonb_build_object('text_hash',encode(sha256(convert_to('本文','UTF8')),'hex'))
  where id='load-p2';
update source_seed set v=v || jsonb_build_object('content_hash',encode(sha256(convert_to('引用','UTF8')),'hex'))
  where id='load-e';
insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
  select 'owner-mvp',id,kind,case when id='load-sv' then 'load-src' else id end,
    case when id='load-src' then 0 when id='load-sv' then 1 when id='load-c' then 0 end,
    'active',now() from source_seed;
select nebula_graph.load_sources(jsonb_agg(jsonb_build_object(
  'owner_id','owner-mvp','id',id,'kind',kind,
  'p',jsonb_build_object('id',id,'owner_id','owner-mvp','node_type',kind),'v',v)))
from source_seed;
set constraints all immediate;
set constraints all deferred;
do $$
begin
  if (select count(*) from source_payloads p join source_seed s using(id,kind)
      where p.owner_id='owner-mvp' and p.body=s.v-array['id','owner_id']) <> 8
  then raise exception 'source payload round trip mismatch'; end if;
  if exists(select from pg_class t cross join pg_roles r where t.oid='nebula_graph.source_payloads'::regclass
    and r.rolname in ('anon','authenticated','service_role','nebula_graph_reader','nebula_graph_writer')
    and has_table_privilege(r.oid,t.oid,'select'))
    or exists(select from pg_roles r where r.rolname in
      ('anon','authenticated','service_role','nebula_graph_reader','nebula_graph_writer')
      and has_function_privilege(r.oid,'nebula_graph.load_sources(jsonb)','execute'))
  then raise exception 'unexpected source load access'; end if;
end $$;
drop table source_seed;
