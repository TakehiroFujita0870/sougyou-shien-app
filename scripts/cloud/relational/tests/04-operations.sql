-- Synthetic operational history and permission checks.
insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
values ('owner-mvp','campaign-1','research_campaign','campaign-1',null,'approved',now()),
       ('owner-mvp','run-1','research_run','run-1',null,'running',now()),
       ('owner-mvp','decision-1','decision','decision-1',null,'active',now());
insert into campaigns(owner_id,id,purpose) values ('owner-mvp','campaign-1','合成調査');
insert into campaign_states(owner_id,campaign_id,aggregate_revision,authorization_revision,
  status,authorized,trial_budget,run_count,expires_at,approved_at,authorization_snapshot_id,scope)
values ('owner-mvp','campaign-1',0,0,'pending_approval',false,2,0,null,null,null,'{}'),
       ('owner-mvp','campaign-1',1,1,'approved',true,2,0,now()+interval '1 day',now(),'auth-1','{}');
insert into research_runs(owner_id,id,campaign_id,model_snapshot,input_snapshot,results,
  authorization_snapshot_id,authorization_revision,started_at,status)
values ('owner-mvp','run-1','campaign-1','synthetic','{}','{}','auth-1',1,now(),'running');
insert into decisions(owner_id,id,body) values ('owner-mvp','decision-1','合成判断');
set constraints all immediate;
set constraints all deferred;
select pg_temp.reject($q$insert into research_runs(owner_id,id,campaign_id,model_snapshot,input_snapshot,results,status)
  values ('other','run-1','campaign-1','synthetic','{}','{}','pending')$q$,'23503');
select pg_temp.reject($q$insert into campaign_states(owner_id,campaign_id,aggregate_revision,authorization_revision,
  status,authorized,trial_budget,run_count,scope) values ('owner-mvp','campaign-1',2,2,'approved',true,1,2,'{}')$q$,'23514');
select pg_temp.reject($q$insert into campaign_states(owner_id,campaign_id,aggregate_revision,authorization_revision,
  status,authorized,trial_budget,run_count,scope,approved_at,authorization_snapshot_id)
  values ('owner-mvp','campaign-1',2,2,'approved',true,2,0,'{}',now(),'missing-expiry')$q$,'23514');
select pg_temp.reject($q$update campaign_states set authorized=false where campaign_id='campaign-1'$q$,'23514');
select pg_temp.reject($q$insert into campaign_states(owner_id,campaign_id,aggregate_revision,authorization_revision,
  status,authorized,trial_budget,run_count,scope,expires_at,approved_at,authorization_snapshot_id)
  values ('owner-mvp','campaign-1',2,1,'running',true,2,1,'{"changed":true}',now()+interval '1 day',now(),'auth-1')$q$,'23514');
select pg_temp.reject($q$insert into record_versions(owner_id,id,kind,family_id,status)
  values ('owner-mvp','run-bad','research_run','run-bad','pending');
  insert into research_runs(owner_id,id,campaign_id,model_snapshot,input_snapshot,results,
  authorization_snapshot_id,authorization_revision,status)
  values ('owner-mvp','run-bad','campaign-1','synthetic','{}','{}','unknown',1,'pending')$q$,'23514');
insert into campaign_states(owner_id,campaign_id,aggregate_revision,authorization_revision,status,authorized,
  trial_budget,run_count,scope,authorization_snapshot_id,prior_authorization_snapshot_id)
  values ('owner-mvp','campaign-1',2,2,'revoked',false,2,0,'{}','auth-2','auth-1');
select pg_temp.reject($q$insert into campaign_states(owner_id,campaign_id,aggregate_revision,
  authorization_revision,status,authorized,trial_budget,run_count,scope,expires_at,approved_at,authorization_snapshot_id)
  values ('owner-mvp','campaign-1',3,1,'approved',true,2,0,'{}',now()+interval '1 day',now(),'auth-1')$q$,'23514');
select pg_temp.reject($q$insert into campaign_states(owner_id,campaign_id,aggregate_revision,
  authorization_revision,status,authorized,trial_budget,run_count,scope,expires_at,approved_at,authorization_snapshot_id)
  values ('owner-mvp','campaign-1',3,3,'approved',true,2,0,'{}',now()+interval '1 day',now(),'auth-3')$q$,'23514');
do $$ begin
  if (select authorized from current_campaign_states where campaign_id='campaign-1')
  then raise exception 'revocation lost'; end if;
end $$;
insert into graph_jobs(owner_id,job_id,brief_id,idea_lineage_root_id,based_on_idea_id,state,
  attempt_count,max_attempts,available_at,candidate_ids,candidate_payload_persisted,
  candidate_manifest_json,candidate_payloads_json,created_at,updated_at)
values ('owner-mvp','job-unknown','report-1','idea-0','idea-0','pending',0,3,now(),null,false,null,null,now(),now()),
       ('owner-mvp','job-empty','report-2','idea-0','idea-0','succeeded',1,3,now(),'{}',true,'[]',
        jsonb_build_object('version',1,'idea_id','idea-0','brief_id','report-2','brief_revision',2,
          'brief_markdown_sha256',repeat('a',64),'candidates','[]'::jsonb)::text,now(),now());
do $$ begin
  if (select candidate_ids is null from graph_jobs where job_id='job-unknown') is not true
    or (select cardinality(candidate_ids) from graph_jobs where job_id='job-empty') <> 0
  then raise exception 'candidate state lost'; end if;
end $$;
select pg_temp.reject($q$update graph_jobs set state='leased' where job_id='job-unknown'$q$,'23514');
select pg_temp.reject($q$update graph_jobs set based_on_idea_id='other-0' where job_id='job-unknown'$q$,'23514');
select pg_temp.reject($q$insert into events(owner_id,event_id,origin,operation,target_kind,target_id,occurred_at)
  values ('owner-mvp','event-bad','audit','edit','idea','other-0',now())$q$,'23503');
insert into events(owner_id,event_id,origin,operation,target_kind,target_id,occurred_at)
values ('owner-mvp','event-1','audit','edit','idea','idea-0',now());
insert into events(owner_id,event_id,origin,operation,target_kind,target_id,legacy_revision,legacy_payload_json)
values ('owner-mvp','history-1','legacy_history','history','idea','idea-0',0,'{"id":"idea-0"}');
insert into events(owner_id,event_id,origin,operation,target_type,target_id,idempotency_key,payload_fingerprint,
  target_resolution,resolution_reason)
values ('owner-mvp','audit-legacy','legacy_audit','edit','idea','deleted-id','key-1',repeat('a',64),
  'legacy_deleted','target absent from retained records');
update graph_jobs set candidate_ids='{}',candidate_manifest_json='[]'
  where job_id='job-unknown';
select pg_temp.reject($q$update graph_jobs set candidate_manifest_json='["other"]'
  where job_id='job-unknown'$q$,'23514');
select pg_temp.reject($q$update graph_jobs set candidate_payloads_json='{}'
  where job_id='job-empty'$q$,'23514');
select pg_temp.reject($q$insert into events(owner_id,event_id,origin,operation,target_id,
  target_resolution,resolution_reason) values ('owner-mvp','bad-audit','audit','edit','deleted-id',
  'legacy_deleted','missing')$q$,'23514');
do $$ begin
  if exists (select from pg_class t cross join pg_roles r
    where t.relnamespace='nebula_graph'::regnamespace and t.relkind='r'
      and r.rolname in ('anon','authenticated','service_role','nebula_graph_reader','nebula_graph_writer')
      and (not t.relrowsecurity or has_table_privilege(r.oid,t.oid,'select,insert,update,delete')))
  then raise exception 'unexpected early access'; end if;
end $$;
set constraints all deferred;
-- An already committed decision cannot acquire a new reference later.
commit;
select pg_temp.reject($q$insert into decision_refs(owner_id,decision_id,target_kind,target_id,position)
  values ('owner-mvp','decision-1','idea_brief_version','report-1',0)$q$,'23514');
