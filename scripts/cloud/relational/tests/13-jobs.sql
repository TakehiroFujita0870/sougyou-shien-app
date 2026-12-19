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
-- A newer brief may supersede a job without fabricating a worker receipt.
create function pg_temp.job_exit(delta jsonb) returns void language sql as $$
 select replace_job_state('job-element-r4',jsonb_set(record,'{properties}',
    (record->'properties')||'{"state":"superseded","lease_owner":null,"lease_token":null,
      "lease_expires_at":null,"updated_at":"2030-01-01T00:00:01+09:00"}'::jsonb||delta))
 from typed_nodes where id='job-r4'
$$;
select pg_temp.reject($q$select pg_temp.job_exit('{}')$q$,'23514');
select pg_temp.reject($q$select pg_temp.job_exit('{"last_transition":"supersede",
  "last_error_code":"stale_version","last_lease_token":"synthetic-token"}')$q$,'23514');
select pg_temp.reject($q$select pg_temp.job_exit('{"state":"failed","last_transition":"fail",
  "last_lease_token":"synthetic-token","last_error_code":"failure","available_at":"2030-01-01T00:00:05+09:00"}')$q$,'23514');
do $$ begin
  begin
    update record_versions set is_head=false where owner_id='owner-mvp' and id='idea-r4';
    insert into record_versions(owner_id,id,kind,family_id,revision,prev_id,status,created_at)
    values ('owner-mvp','idea-r4-next','idea','idea-r4',1,'idea-r4','draft',now());
    insert into ideas(owner_id,id,title) values ('owner-mvp','idea-r4-next','合成改訂');
    perform pg_temp.reject($q$select pg_temp.job_exit('{"last_transition":"supersede",
      "last_error_code":"stale_version","last_lease_token":"wrong"}')$q$,'23514');
    begin
      perform pg_temp.job_exit('{}');
      raise sqlstate 'Z0001';
    exception when sqlstate 'Z0001' then null; end;
    perform pg_temp.job_exit('{"last_transition":"supersede","last_error_code":"stale_version",
      "last_lease_token":"synthetic-token"}');
    raise sqlstate 'Z0001';
  exception when sqlstate 'Z0001' then null; end;
  begin
    for i in 1..3 loop
      perform pg_temp.job_exit(jsonb_build_object('state',case when i=3 then 'failed' else 'pending' end,
        'last_transition','fail','last_lease_token',case when i=1 then 'synthetic-token' else 'lease-'||i end,
        'last_error_code','failure','updated_at','2030-01-01T00:00:0'||(2*i)||'+09:00',
        'available_at','2030-01-01T00:00:0'||(2*i+1)||'+09:00'));
      if i<3 then
        perform pg_temp.job_exit(jsonb_build_object('state','leased','attempt_count',i+1,'lease_owner','worker',
          'lease_token','lease-'||(i+1),'lease_expires_at','2030-01-01T00:02:00+09:00',
          'updated_at','2030-01-01T00:00:0'||(2*i+1)||'+09:00'));
      end if;
    end loop;
    if not exists(select from graph_jobs where job_id='job-r4' and state='failed'
        and available_at='2030-01-01T00:00:07+09:00') then raise exception 'final failure lost'; end if;
    raise sqlstate 'Z0001';
  exception when sqlstate 'Z0001' then null; end;
end $$;
drop function pg_temp.job_exit(jsonb);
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
