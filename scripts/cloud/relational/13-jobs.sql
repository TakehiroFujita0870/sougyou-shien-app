-- Private replacement of an existing job's state. The caller owns the transaction.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;

-- The original seal remains in force for every other operation property row.
drop trigger append_only on operation_property_keys;
create function guard_job_property_keys() returns trigger language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  if tg_op='UPDATE' and old.kind='FounderGraphJob' and
    (new.owner_id,new.id,new.kind)=(old.owner_id,old.id,old.kind)
  then return new; end if;
  raise check_violation using message='operation properties are sealed';
end $$;
create trigger append_only before update or delete on operation_property_keys
  for each row execute function guard_job_property_keys();

create function replace_job_state(p_element text,p_record jsonb) returns void
language plpgsql security invoker set search_path=pg_catalog,nebula_graph,pg_temp as $$
declare j graph_jobs%rowtype; shape operation_shapes%rowtype; p jsonb; previous jsonb;
  new_keys text[]; times jsonb; next_state text; next_attempt integer; at_time timestamptz;
  lease_time timestamptz; manifest text; payload text; allowed text[];
begin
  select * into shape from operation_shapes where owner_id='owner-mvp' and element_id=p_element
    and kind='FounderGraphJob';
  if not found or jsonb_typeof(p_record) is distinct from 'object'
    or p_record-array['record_type','element_id','labels','properties']<>'{}'::jsonb
    or p_record->>'record_type' is distinct from 'node'
    or p_record->>'element_id' is distinct from p_element
    or p_record->'labels' is distinct from to_jsonb(shape.labels)
  then raise check_violation using message='invalid job identity'; end if;
  p:=p_record->'properties';
  perform operation_validate_keys(p,array['id','owner_id','brief_id','idea_lineage_root_id','based_on_idea_id',
    'state','attempt_count','max_attempts','available_at','lease_owner','lease_token','lease_expires_at',
    'last_transition','last_lease_token','last_error_code','candidate_manifest_json','candidate_payloads_json',
    'created_at','updated_at']);
  if p->>'id' is distinct from shape.id or p->>'owner_id' is distinct from shape.owner_id then
    raise check_violation using message='invalid job owner or id'; end if;
  select * into j from graph_jobs where (owner_id,job_id)=(shape.owner_id,shape.id) for update;
  if not found then raise check_violation using message='missing job'; end if;
  select q.p into previous from operation_properties q where (q.owner_id,q.id,q.kind)=
    (shape.owner_id,shape.id,'FounderGraphJob');
  if p=previous then return; end if;
  if (p->>'brief_id',p->>'idea_lineage_root_id',p->>'based_on_idea_id',p->>'max_attempts',p->>'created_at')
    is distinct from (previous->>'brief_id',previous->>'idea_lineage_root_id',previous->>'based_on_idea_id',
      previous->>'max_attempts',previous->>'created_at') then
    raise check_violation using message='job identity changed'; end if;
  next_state:=p->>'state'; next_attempt:=(p->>'attempt_count')::integer;
  at_time:=(p->>'updated_at')::timestamptz; lease_time:=(p->>'lease_expires_at')::timestamptz;
  manifest:=p->>'candidate_manifest_json'; payload:=p->>'candidate_payloads_json';
  if at_time is null or at_time<j.updated_at or next_attempt is null or
    not coalesce(
      (j.state='pending' and next_state='pending' and next_attempt=j.attempt_count) or
      (j.state in ('pending','leased') and next_state='leased' and next_attempt=j.attempt_count+1
        and j.available_at<=at_time and (j.state='pending' or j.lease_expires_at<=at_time)
        and lease_time>at_time) or
      (j.state='leased' and next_state='leased' and next_attempt=j.attempt_count
        and p->>'lease_token'=j.lease_token and p->>'lease_owner'=j.lease_owner
        and lease_time=j.lease_expires_at and at_time<j.lease_expires_at) or
      (j.state='leased' and next_state in ('pending','succeeded','failed','superseded')
        and next_attempt=j.attempt_count and (at_time<j.lease_expires_at or next_state='superseded' or
          (next_state='failed' and j.attempt_count=j.max_attempts and at_time>=j.lease_expires_at))) or
      (j.state='pending' and next_state='superseded' and next_attempt=j.attempt_count),false)
  then raise check_violation using message='invalid job transition'; end if;
  if next_state='superseded' and not exists (
    select from record_versions v where v.owner_id=j.owner_id and v.is_head
      and v.family_id=j.idea_lineage_root_id and
      ((v.kind='idea' and v.id<>j.based_on_idea_id) or
       (v.kind='idea_brief_version' and v.id<>j.brief_id))
  ) then raise check_violation using message='job still references current versions'; end if;
  if j.state=next_state and next_attempt=j.attempt_count then
    if j.candidate_manifest_json is not null or j.candidate_payloads_json is not null
      or payload is null or manifest is null or (payload::jsonb->>'brief_id') is distinct from j.brief_id
      or (payload::jsonb->>'idea_id') is distinct from j.based_on_idea_id
      or jsonb_typeof(payload::jsonb->'candidates') is distinct from 'array'
      or manifest::jsonb is distinct from jsonb_path_query_array(payload::jsonb,'$.candidates[*].candidate_id')
      or jsonb_array_length(manifest::jsonb)<>jsonb_array_length(payload::jsonb->'candidates')
    then raise check_violation using message='invalid job candidate staging'; end if;
  end if;
  allowed:=case
    when next_state='leased' and next_attempt=j.attempt_count+1 then
      array['state','attempt_count','lease_owner','lease_token','lease_expires_at','updated_at']
    when j.state=next_state then
      array['candidate_manifest_json','candidate_payloads_json','updated_at']
    when next_state='superseded' then
      array['state','lease_owner','lease_token','lease_expires_at','last_transition','last_lease_token','last_error_code','updated_at']
    when next_state in ('pending','failed') then
      array['state','lease_owner','lease_token','lease_expires_at','last_transition','last_lease_token','last_error_code','available_at','updated_at']
    else array['state','lease_owner','lease_token','lease_expires_at','last_transition','last_lease_token','last_error_code','updated_at'] end;
  if (p-allowed) is distinct from (previous-allowed) then
    raise check_violation using message='unrelated job fields changed'; end if;
  if next_state='leased' and (nullif(btrim(p->>'lease_owner'),'') is null
    or nullif(btrim(p->>'lease_token'),'') is null or lease_time is null
    or (next_attempt=j.attempt_count+1 and lease_time>at_time+interval '3600 seconds'))
  then raise check_violation using message='invalid job lease'; end if;
  if next_state='succeeded' and (p->>'last_transition' is distinct from 'complete'
    or p->>'last_lease_token' is distinct from j.lease_token or p->>'last_error_code' is not null)
    or next_state='superseded' and not coalesce(
      ((p->'last_transition',p->'last_lease_token',p->'last_error_code') is not distinct from
        (previous->'last_transition',previous->'last_lease_token',previous->'last_error_code')) or
      (j.state='leased' and at_time<j.lease_expires_at and p->>'last_transition'='supersede'
        and p->>'last_lease_token'=j.lease_token and p->>'last_error_code'='stale_version'),false)
    or j.state='leased' and next_state in ('pending','failed') and (
      (next_state='failed')<>(j.attempt_count=j.max_attempts) or not coalesce(
        (at_time<j.lease_expires_at and p->>'last_transition'='fail'
          and p->>'last_lease_token'=j.lease_token and nullif(p->>'last_error_code','') is not null
          and (p->>'available_at')::timestamptz>=at_time) or
        (next_state='failed' and at_time>=j.lease_expires_at and p->>'last_error_code'='attempts_exhausted'
          and (p->'last_transition',p->'last_lease_token',p->'available_at') is not distinct from
            (previous->'last_transition',previous->'last_lease_token',previous->'available_at')),false))
  then raise check_violation using message='invalid job transition receipt'; end if;
  update graph_jobs set state=next_state,attempt_count=next_attempt,
    available_at=(p->>'available_at')::timestamptz,lease_owner=p->>'lease_owner',
    lease_token=p->>'lease_token',lease_expires_at=lease_time,last_transition=p->>'last_transition',
    last_lease_token=p->>'last_lease_token',last_error_code=p->>'last_error_code',
    candidate_ids=case when manifest is not null then array(select jsonb_array_elements_text(manifest::jsonb)) end,
    candidate_payload_persisted=payload is not null,candidate_manifest_json=manifest,
    candidate_payloads_json=payload,updated_at=at_time
  where (owner_id,job_id)=(shape.owner_id,shape.id);
  select coalesce(array_agg(key),'{}') into new_keys from jsonb_object_keys(p) key;
  times:=operation_pick(p,array['available_at','lease_expires_at','created_at','updated_at']);
  update operation_property_keys set keys=new_keys,time_strings=times
    where (owner_id,id,kind)=(shape.owner_id,shape.id,'FounderGraphJob');
  if (select q.p from operation_properties q where (q.owner_id,q.id,q.kind)=
      (shape.owner_id,shape.id,'FounderGraphJob')) is distinct from p then
    raise check_violation using message='job projection mismatch'; end if;
end $$;
revoke all on function guard_job_property_keys(),replace_job_state(text,jsonb)
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
commit;
