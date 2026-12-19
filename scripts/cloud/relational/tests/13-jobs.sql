-- Synthetic job lifecycle, exact property spelling, and rejected mutations.
insert into operation_shapes(owner_id,id,kind,element_id,labels)
values ('owner-mvp','job-r4','FounderGraphJob','job-element-r4',array['FounderGraphJob']);
create temporary table job_fixture as select record from typed_nodes where id='job-r4';
select replace_job_state('job-element-r4',record || jsonb_build_object('properties',
  (record->'properties')||jsonb_build_object('state','leased','attempt_count',1,
    'lease_owner','worker','lease_token','synthetic-token','lease_expires_at','2030-01-01T00:01:00.020000+09:00',
    'updated_at','2030-01-01T00:00:00.030000+09:00'))) from job_fixture;
do $$ begin
  if not exists (select from typed_nodes where id='job-r4' and record->'properties'->>'state'='leased'
    and record->'properties'->>'lease_expires_at'='2030-01-01T00:01:00.020000+09:00')
  then raise exception 'lease projection mismatch'; end if;
end $$;
select pg_temp.reject($q$select replace_job_state('job-element-r4',jsonb_set(record,
  '{properties,owner_id}','"other"')) from typed_nodes where id='job-r4'$q$,'23514');
select pg_temp.reject($q$select replace_job_state('job-element-r4',jsonb_set(record,
  '{properties,brief_id}','"report-1"')) from typed_nodes where id='job-r4'$q$,'23514');
select pg_temp.reject($q$select replace_job_state('job-element-r4',jsonb_set(record,
  '{properties,attempt_count}','3')) from typed_nodes where id='job-r4'$q$,'23514');
select pg_temp.reject($q$select replace_job_state('missing',record) from job_fixture$q$,'23514');
select pg_temp.reject($q$select replace_job_state('job-element-r4',jsonb_set(record,'{properties}',
  (record->'properties')||'{"state":"succeeded","last_transition":"complete","last_lease_token":"wrong",'
    '"updated_at":"2030-01-01T00:00:01.000000+09:00"}'::jsonb)) from typed_nodes where id='job-r4'$q$,'23514');
select replace_job_state('job-element-r4',jsonb_set(record,'{properties}',
  ((record->'properties') - array['lease_owner','lease_token','lease_expires_at'])||
  jsonb_build_object('state','succeeded','last_transition','complete','last_lease_token','synthetic-token',
    'updated_at','2030-01-01T00:00:01.000000+09:00')))
from typed_nodes where id='job-r4';
set constraints all immediate;
set constraints all deferred;
do $$ begin
  if not exists (select from typed_nodes where id='job-r4' and record->'properties'->>'state'='succeeded'
    and not (record->'properties' ? 'lease_token')
    and record->'properties'->>'updated_at'='2030-01-01T00:00:01.000000+09:00')
  then raise exception 'completion projection mismatch'; end if;
end $$;
