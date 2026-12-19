-- Synthetic relation round trip, including absent legacy basis and revision.
insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at,egress_policy)
  values ('owner-mvp','loaded-rel','relation_assertion','loaded-family',1,'proposed',now(),'local_only');
select nebula_graph.load_relations(jsonb_build_array(jsonb_build_object(
  'owner_id','owner-mvp','id','loaded-rel','kind','relation_assertion','p','{}'::jsonb,
  'v',jsonb_build_object('source_kind','idea','source_id','idea-0','predicate','ADDRESSES',
    'target_kind','claim','target_id','cl','assertion_family_id','loaded-family',
    'basis',null,'confidence',null,'evidence_ids',jsonb_build_array('ev'),
    'valid_from','2026-01-01T00:00:00+00:00','expires_at',null,
    'provenance_id','synthetic-prov','based_on_brief_id','report-2',
    'based_on_brief_revision',null,'based_on_brief_section_index',0,
    'based_on_brief_quote_start',null,'based_on_brief_quote_end',null))));
set constraints all immediate;
commit;
do $$
declare b jsonb;
begin
  select body into strict b from relation_payloads where owner_id='owner-mvp' and id='loaded-rel';
  if b->>'source_id'<>'idea-0' or b->>'target_id'<>'cl' or b->>'predicate'<>'ADDRESSES'
    or b->>'assertion_family_id'<>'loaded-family' or b->>'provenance_id'<>'synthetic-prov'
    or b->'evidence_ids'<>'["ev"]'::jsonb or b->>'based_on_brief_id'<>'report-2'
    or b->>'based_on_brief_revision' is not null or b->>'basis' is not null
    or b->>'valid_from'<>'2026-01-01T00:00:00+00:00'
  then raise exception 'relation round trip differs'; end if;
end $$;
select pg_temp.reject($q$insert into relation_evidence values ('owner-mvp','loaded-rel','old-ev',1)$q$,'23514');
-- Ordered legacy references are preserved, without granting access to old-ev.
insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
  values ('owner-mvp','loaded-old','relation_assertion','old-family',1,'proposed',now());
select nebula_graph.load_relations(jsonb_build_array(jsonb_build_object(
  'owner_id','owner-mvp','id','loaded-old','kind','relation_assertion','p','{}'::jsonb,
  'v',jsonb_build_object('source_kind','idea','source_id','idea-0','predicate','ADDRESSES',
    'target_kind','claim','target_id','cl','assertion_family_id','old-family',
    'basis','external_evidence','confidence',0.4,'evidence_ids',jsonb_build_array('old-ev','ev'),
    'valid_from','2026-01-01T09:00:00+09:00','expires_at','2027-01-01T09:00:00+09:00',
    'provenance_id','old-prov','based_on_brief_id',null,'based_on_brief_revision',null,
    'based_on_brief_section_index',null,'based_on_brief_quote_start',null,'based_on_brief_quote_end',null))));
set constraints all immediate;
commit;
do $$
declare b jsonb;
begin
  select body into strict b from relation_payloads where owner_id='owner-mvp' and id='loaded-old';
  if b->'evidence_ids'<>'["old-ev","ev"]'::jsonb
    or b->>'expires_at'<>'2027-01-01T09:00:00+09:00'
    or b->>'valid_from'<>'2026-01-01T09:00:00+09:00'
    or (select egress_policy from record_versions where id='old-ev') <> 'local_only'
  then raise exception 'legacy relation round trip differs'; end if;
  if has_function_privilege('nebula_graph_reader','nebula_graph.load_relations(jsonb)','execute')
    or has_table_privilege('authenticated','nebula_graph.relation_payloads','select')
  then raise exception 'unexpected migration access'; end if;
end $$;
select pg_temp.reject($q$
  insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
    values ('owner-mvp','bad-load','relation_assertion','bad-family',1,'proposed',now());
  select nebula_graph.load_relations(jsonb_build_array(jsonb_build_object(
    'owner_id','owner-mvp','id','bad-load','kind','relation_assertion','p','{}'::jsonb,
    'v',jsonb_build_object('assertion_family_id','wrong-family','evidence_ids','[]'::jsonb))))
  $q$,'23514');
