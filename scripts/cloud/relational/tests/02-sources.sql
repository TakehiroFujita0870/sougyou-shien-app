-- Synthetic source chains, including legacy references without quote offsets.
update record_versions set is_head=false where owner_id='owner-mvp' and id='report-1';
insert into record_versions(owner_id,id,kind,family_id,revision,prev_id,created_at)
  values ('owner-mvp','report-2','idea_brief_version','idea-0',2,'report-1',now());
insert into reports(owner_id,id,idea_version_id,change_reason)
  values ('owner-mvp','report-2','idea-0','revision');
insert into report_sections(owner_id,report_id,section_no)
  select 'owner-mvp','report-2',n from generate_series(0,7) n;
insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at,egress_policy)
values ('owner-mvp','src','source','src',0,'active',now(),'shareable'),
       ('owner-mvp','sv','source_revision','src',1,'active',now(),'shareable'),
       ('owner-mvp','pass','content_chunk','pass',null,'active',now(),'shareable'),
       ('owner-mvp','cl','claim','cl',0,'active',now(),'shareable'),
       ('owner-mvp','ev','evidence','ev',null,'active',now(),'shareable'),
       ('owner-mvp','old-ev','evidence','old-ev',null,'active',now(),'local_only'),
       ('owner-mvp','facet','facet','facet',null,'active',now(),'shareable');
insert into sources(owner_id,id,title,source_kind,current_version_id)
  values ('owner-mvp','src','資料','document','sv');
insert into source_versions(owner_id,id,source_id,content,content_hash,retrieved_at)
  values ('owner-mvp','sv','src','引用本文',encode(sha256(convert_to('引用本文','UTF8')),'hex'),now());
insert into passages(owner_id,id,source_version_id,ordinal,start_pos,end_pos,text_hash,excerpt_or_locator)
  values ('owner-mvp','pass','sv',0,0,2,encode(sha256(convert_to('引用','UTF8')),'hex'),'引用');
insert into claims(owner_id,id,text,claim_type,classification,confidence,legacy_evidence_ids)
  values ('owner-mvp','cl','主張','fact','fact',0.8,array['ev']);
insert into evidence(owner_id,id,claim_id,source_version_id,passage_id,start_pos,end_pos,content_hash,locator,polarity,confidence)
  values ('owner-mvp','ev','cl','sv','pass',0,2,encode(sha256(convert_to('引用','UTF8')),'hex'),'chars:0-2','supports',0.7);
insert into evidence(owner_id,id,source_version_id,legacy_chunk_id,polarity,confidence)
  values ('owner-mvp','old-ev','sv','pass','neutral',0.5);
insert into facets(owner_id,id,namespace,value,normalized_value)
  values ('owner-mvp','facet','地域','福島','福島');
insert into section_claims values ('owner-mvp','report-2',0,0,'cl');
insert into section_evidence values ('owner-mvp','report-2',0,0,'ev');
set constraints all immediate;
set constraints all deferred;
commit;
select pg_temp.reject($q$update claims set text='変更' where id='cl'$q$,'23514');
select pg_temp.reject($q$insert into section_evidence values ('owner-mvp','report-2',0,1,'ev')$q$,'23514');
select pg_temp.reject($q$insert into evidence(owner_id,id,claim_id,source_version_id,passage_id,start_pos,end_pos,content_hash,locator,polarity,confidence)
  values ('owner-mvp','bad','cl','sv','pass',0,null,'bad','chars:0-2','supports',0.5)$q$,'23514');
select pg_temp.reject($q$insert into passages(owner_id,id,source_version_id,ordinal,start_pos,end_pos,text_hash,excerpt_or_locator)
  values ('other','p','sv',0,0,2,encode(sha256(convert_to('引用','UTF8')),'hex'),'引用')$q$,'23503');
select pg_temp.reject($q$insert into facets(owner_id,id,namespace,value,normalized_value)
  values ('owner-mvp','f2','region','Fukushima','wrong')$q$,'23514');
select pg_temp.reject($q$insert into evidence(owner_id,id,material_id,polarity,confidence)
  values ('owner-mvp','bad','material-only','neutral',0.5)$q$,'23514');
select pg_temp.reject($q$
  insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
    values ('owner-mvp','bad-pass','content_chunk','bad-pass',null,'active',now());
  insert into passages(owner_id,id,source_version_id,ordinal,start_pos,end_pos,text_hash,excerpt_or_locator)
    values ('owner-mvp','bad-pass','sv',1,0,2,'bad','引用')$q$,'23514');
do $$
begin
  if (select claim_id is not null or passage_id is not null from evidence where id='old-ev')
     or (select legacy_chunk_id from evidence where id='old-ev') <> 'pass'
     or (select legacy_evidence_ids from claims where id='cl') <> array['ev']
  then raise exception 'legacy references lost'; end if;
  if exists (select from pg_class t cross join pg_roles r
    where t.relnamespace='nebula_graph'::regnamespace and t.relkind='r'
      and r.rolname in ('anon','authenticated','service_role','nebula_graph_reader','nebula_graph_writer')
      and (not t.relrowsecurity or has_table_privilege(r.oid,t.oid,'select,insert,update,delete')))
  then raise exception 'unexpected early access'; end if;
end $$;

-- An appended source version must be the anchor's current version at commit.
select pg_temp.reject($q$
  update record_versions set is_head=false where owner_id='owner-mvp' and id='sv';
  insert into record_versions(owner_id,id,kind,family_id,revision,prev_id,status,created_at)
    values ('owner-mvp','sv2','source_revision','src',2,'sv','active',now());
  insert into source_versions(owner_id,id,source_id,content,content_hash,retrieved_at)
    values ('owner-mvp','sv2','src','次版',encode(sha256(convert_to('次版','UTF8')),'hex'),now())
  $q$,'23514');
update record_versions set is_head=false where owner_id='owner-mvp' and id='sv';
insert into record_versions(owner_id,id,kind,family_id,revision,prev_id,status,created_at)
  values ('owner-mvp','sv2','source_revision','src',2,'sv','active',now());
insert into source_versions(owner_id,id,source_id,content,content_hash,retrieved_at)
  values ('owner-mvp','sv2','src','次版',encode(sha256(convert_to('次版','UTF8')),'hex'),now());
update sources set current_version_id='sv2' where owner_id='owner-mvp' and id='src';
set constraints all immediate;
set constraints all deferred;
select pg_temp.reject($q$update sources set current_version_id='sv' where id='src'$q$,'23514');
select pg_temp.reject($q$update source_versions set content='変更' where id='sv'$q$,'23514');
select pg_temp.reject($q$
  insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
    values ('owner-mvp','bad-legacy','evidence','bad-legacy',null,'active',now());
  insert into evidence(owner_id,id,source_version_id,legacy_chunk_id,polarity,confidence)
    values ('owner-mvp','bad-legacy','sv2','pass','neutral',0.5)
  $q$,'23503');
select pg_temp.reject($q$insert into evidence(owner_id,id,source_version_id,legacy_chunk_id,material_id,polarity,confidence)
  values ('owner-mvp','bad','sv','pass','legacy-material','neutral',0.5)$q$,'23514');
