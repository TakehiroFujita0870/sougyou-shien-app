-- Private, invoker-only import of operation records. No runtime grants.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;
alter table campaign_states add column purpose text, add column internal_transition boolean,
  add column expires_at_text text, add column approved_at_text text;
alter table campaign_states alter column recorded_at drop not null, alter column recorded_at drop default;
alter table research_runs add column started_at_text text, add column finished_at_text text;
-- Legacy audit references may point to records no longer retained. Preserve the
-- original identifiers without treating them as permission to retrieve a body.
alter table events add column legacy_source_revision_id text, add column legacy_content_chunk_ids text[];
alter table events add check(origin='legacy_audit' or
  (legacy_source_revision_id is null and legacy_content_chunk_ids is null));
create or replace view current_campaign_states with (security_invoker=true) as
  select distinct on (owner_id,campaign_id) * from campaign_states
  order by owner_id,campaign_id,aggregate_revision desc;

-- Only key presence and timestamp spelling are retained for the three auxiliary
-- Neo4j labels. Their values live in the corresponding typed tables.
create table operation_property_keys (
  owner_id text not null, id text not null, kind text not null
    check(kind in ('FounderGraphAudit','FounderGraphHistory','FounderGraphJob')),
  keys text[] not null, time_strings jsonb not null default '{}',
  primary key(owner_id,id,kind)
);
select seal_version_table('nebula_graph.operation_property_keys'::regclass);

create function operation_pick(obj jsonb, keys text[]) returns jsonb language sql immutable
set search_path=pg_catalog,nebula_graph,pg_temp as $$
  select coalesce(jsonb_object_agg(key,value),'{}'::jsonb) from jsonb_each(obj) where key=any(keys)
$$;
create function operation_validate_keys(obj jsonb, allowed text[]) returns void language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  if jsonb_typeof(obj) is distinct from 'object' or exists (
    select from jsonb_object_keys(obj) k where not (k=any(allowed)))
  then raise check_violation using message='unknown operation fields'; end if;
end $$;

create function load_operations(batch jsonb) returns void language plpgsql security invoker
set search_path=pg_catalog,nebula_graph,pg_temp as $$
declare n record; q jsonb; common text[]:=array['id','owner_id','egress_policy','revision','supersedes_id',
  'created_at','updated_at','provenance','status'];
  target_kind text; target_id text; k text[]; times jsonb; pos bigint; ref text; ref_kind text;
begin
  if jsonb_typeof(batch) is distinct from 'array' then raise check_violation; end if;
  -- Parents before dependants, independently of input order.
  for n in select * from jsonb_to_recordset(batch) as x(owner_id text,id text,kind text,p jsonb,v jsonb)
    where kind='research_campaign' loop
    q:=n.v;
    perform operation_validate_keys(q,common||array['purpose','scope','questions','target_idea_id',
      'allowed_categories','external_sources','trial_budget','run_count','expires_at','approved_at',
      'authorization_snapshot_id','prior_authorization_snapshot_id','authorization_revision',
      'aggregate_revision','authorized','_internal_transition']);
    if q->>'id' is distinct from n.id or q->>'owner_id' is distinct from n.owner_id then raise check_violation; end if;
    insert into campaigns(owner_id,id,purpose) values(n.owner_id,n.id,q->>'purpose');
    insert into campaign_states(owner_id,campaign_id,aggregate_revision,authorization_revision,status,
      authorized,trial_budget,run_count,expires_at,approved_at,authorization_snapshot_id,
      prior_authorization_snapshot_id,target_idea_id,scope,questions,allowed_categories,external_sources,
      recorded_at,purpose,internal_transition,expires_at_text,approved_at_text)
    values(n.owner_id,n.id,(q->>'aggregate_revision')::int,(q->>'authorization_revision')::int,q->>'status',
      (q->>'authorized')::boolean,(q->>'trial_budget')::int,(q->>'run_count')::int,
      (q->>'expires_at')::timestamptz,(q->>'approved_at')::timestamptz,q->>'authorization_snapshot_id',
      q->>'prior_authorization_snapshot_id',q->>'target_idea_id',q->'scope',
      array(select jsonb_array_elements_text(q->'questions')),
      array(select jsonb_array_elements_text(q->'allowed_categories')),
      array(select jsonb_array_elements_text(q->'external_sources')),null,q->>'purpose',(q->>'_internal_transition')::boolean,
      q->>'expires_at',q->>'approved_at');
  end loop;
  -- Legacy history contains a previous campaign snapshot, not a new campaign ID.
  for n in select * from jsonb_to_recordset(batch) as x(owner_id text,id text,kind text,p jsonb,v jsonb)
    where kind='FounderGraphHistory' and v ? 'purpose' and exists (select from campaigns c
      where c.owner_id=x.owner_id and c.id=x.p->>'target_id') loop
    q:=n.v;
    if q->>'id' is distinct from n.p->>'target_id' or q->>'owner_id' is distinct from n.owner_id then
      raise check_violation; end if;
    perform operation_validate_keys(q,common||array['node_type','purpose','scope','questions','target_idea_id',
      'allowed_categories','external_sources','trial_budget','run_count','expires_at','approved_at',
      'authorization_snapshot_id','prior_authorization_snapshot_id','authorization_revision',
      'aggregate_revision','authorized','_internal_transition']);
    insert into campaign_states(owner_id,campaign_id,aggregate_revision,authorization_revision,status,
      authorized,trial_budget,run_count,expires_at,approved_at,authorization_snapshot_id,
      prior_authorization_snapshot_id,target_idea_id,scope,questions,allowed_categories,external_sources,
      recorded_at,purpose,internal_transition,expires_at_text,approved_at_text)
    values(n.owner_id,q->>'id',(q->>'aggregate_revision')::int,(q->>'authorization_revision')::int,q->>'status',
      (q->>'authorized')::boolean,(q->>'trial_budget')::int,(q->>'run_count')::int,
      (q->>'expires_at')::timestamptz,(q->>'approved_at')::timestamptz,q->>'authorization_snapshot_id',
      q->>'prior_authorization_snapshot_id',q->>'target_idea_id',q->'scope',
      array(select jsonb_array_elements_text(q->'questions')),
      array(select jsonb_array_elements_text(q->'allowed_categories')),
      array(select jsonb_array_elements_text(q->'external_sources')),null,q->>'purpose',(q->>'_internal_transition')::boolean,
      q->>'expires_at',q->>'approved_at');
  end loop;
  for n in select * from jsonb_to_recordset(batch) as x(owner_id text,id text,kind text,p jsonb,v jsonb)
    where kind='research_run' loop
    q:=n.v;
    perform operation_validate_keys(q,common||array['campaign_id','model_snapshot','input_snapshot','results',
      'sources','evidence_ids','failures','authorization_snapshot_id','authorization_revision','parent_run_id',
      'started_at','finished_at','transport_retries']);
    if q->>'id' is distinct from n.id or q->>'owner_id' is distinct from n.owner_id then raise check_violation; end if;
    insert into research_runs(owner_id,id,campaign_id,model_snapshot,input_snapshot,results,sources,failures,
      transport_retries,authorization_snapshot_id,authorization_revision,parent_run_id,supersedes_id,
      started_at,finished_at,status,started_at_text,finished_at_text)
    values(n.owner_id,n.id,q->>'campaign_id',q->>'model_snapshot',q->'input_snapshot',q->'results',
      array(select jsonb_array_elements_text(q->'sources')),array(select jsonb_array_elements_text(q->'failures')),
      coalesce(q->'transport_retries','[]'),q->>'authorization_snapshot_id',(q->>'authorization_revision')::int,
      q->>'parent_run_id',q->>'supersedes_id',(q->>'started_at')::timestamptz,(q->>'finished_at')::timestamptz,q->>'status',
      q->>'started_at',q->>'finished_at');
    for ref,pos in select value,ordinality from jsonb_array_elements_text(q->'evidence_ids') with ordinality loop
      insert into run_evidence(owner_id,run_id,position,evidence_id) values(n.owner_id,n.id,pos-1,ref);
    end loop;
  end loop;
  for n in select * from jsonb_to_recordset(batch) as x(owner_id text,id text,kind text,p jsonb,v jsonb)
    where kind='decision' loop
    q:=n.v;
    perform operation_validate_keys(q,common||array['text','claim_ids','report_ids','experiment_ids']);
    if q->>'id' is distinct from n.id or q->>'owner_id' is distinct from n.owner_id then raise check_violation; end if;
    insert into decisions(owner_id,id,body) values(n.owner_id,n.id,q->>'text');
    foreach ref_kind in array array['claim','idea_brief_version','experiment'] loop
      for ref,pos in select value,ordinality from jsonb_array_elements_text(q->case ref_kind
        when 'claim' then 'claim_ids' when 'idea_brief_version' then 'report_ids' else 'experiment_ids' end)
        with ordinality loop
        insert into decision_refs(owner_id,decision_id,target_kind,target_id,position)
          values(n.owner_id,n.id,ref_kind,ref,pos-1);
      end loop;
    end loop;
  end loop;
  for n in select * from jsonb_to_recordset(batch) as x(owner_id text,id text,kind text,p jsonb,v jsonb)
    where kind in ('FounderGraphAudit','FounderGraphHistory','FounderGraphJob') loop
    q:=n.p;
    if q->>'id' is distinct from n.id or q->>'owner_id' is distinct from n.owner_id then raise check_violation; end if;
    if n.kind='FounderGraphJob' then
      perform operation_validate_keys(q,array['id','owner_id','brief_id','idea_lineage_root_id','based_on_idea_id',
        'state','attempt_count','max_attempts','available_at','lease_owner','lease_token','lease_expires_at',
        'last_transition','last_lease_token','last_error_code','candidate_manifest_json','candidate_payloads_json',
        'created_at','updated_at']);
      insert into graph_jobs(owner_id,job_id,brief_id,idea_lineage_root_id,based_on_idea_id,state,attempt_count,
        max_attempts,available_at,lease_owner,lease_token,lease_expires_at,last_transition,last_lease_token,
        last_error_code,candidate_ids,candidate_payload_persisted,candidate_manifest_json,candidate_payloads_json,
        created_at,updated_at)
      values(n.owner_id,n.id,q->>'brief_id',q->>'idea_lineage_root_id',q->>'based_on_idea_id',q->>'state',
        (q->>'attempt_count')::int,(q->>'max_attempts')::int,(q->>'available_at')::timestamptz,
        q->>'lease_owner',q->>'lease_token',(q->>'lease_expires_at')::timestamptz,q->>'last_transition',
        q->>'last_lease_token',q->>'last_error_code',case when q->>'candidate_manifest_json' is not null then
          array(select jsonb_array_elements_text((q->>'candidate_manifest_json')::jsonb)) end,
        q->>'candidate_payloads_json' is not null,q->>'candidate_manifest_json',q->>'candidate_payloads_json',
        (q->>'created_at')::timestamptz,(q->>'updated_at')::timestamptz);
    else
      perform operation_validate_keys(q,case when n.kind='FounderGraphAudit' then
        array['id','owner_id','actor','operation','target_id','target_type','revision','idempotency_key','payload_fingerprint',
          'source_revision_id','content_chunk_ids']
        else array['id','owner_id','target_id','revision','payload_json'] end);
      target_id:=q->>'target_id';
      select kind into target_kind from record_versions where owner_id=n.owner_id and id=target_id
        and (n.kind='FounderGraphHistory' or kind=q->>'target_type');
      if n.kind='FounderGraphHistory' and jsonb_typeof(n.v)='object'
        and (select count(*) from jsonb_object_keys(n.v))=3
        and n.v ?& array['id','node_type','revision'] then
        if n.v->>'id' is distinct from target_id or target_kind is null
          or n.v->>'node_type' is distinct from target_kind
          or jsonb_typeof(n.v->'revision') is distinct from 'number'
          or coalesce(n.v->>'revision','') !~ '^[0-9]+$'
          or (n.v->>'revision')::int is distinct from (q->>'revision')::int
        then raise check_violation using message='legacy history reference mismatch'; end if;
      elsif n.kind='FounderGraphHistory' and target_kind='research_campaign' and not coalesce(n.v ? 'purpose',false)
      then raise check_violation using message='incomplete campaign history';
      end if;
      if n.kind='FounderGraphAudit' and (
        (q->'source_revision_id' is not null and q->'source_revision_id'<>'null'::jsonb
          and jsonb_typeof(q->'source_revision_id')<>'string') or
        (q->'content_chunk_ids' is not null and q->'content_chunk_ids'<>'null'::jsonb and
          (jsonb_typeof(q->'content_chunk_ids')<>'array' or exists (
            select from jsonb_array_elements(q->'content_chunk_ids') x where jsonb_typeof(x)<>'string')))
      ) then raise check_violation using message='invalid legacy audit references'; end if;
      insert into events(owner_id,event_id,origin,operation,target_kind,target_type,target_id,target_resolution,
        resolution_reason,occurred_at,legacy_revision,legacy_payload_json,actor,idempotency_key,payload_fingerprint,
        legacy_source_revision_id,legacy_content_chunk_ids)
      values(n.owner_id,n.id,case n.kind when 'FounderGraphAudit' then 'legacy_audit' else 'legacy_history' end,
        coalesce(q->>'operation','history'),target_kind,q->>'target_type',target_id,
        case when target_kind is null then 'legacy_unknown' else 'resolved' end,
        case when target_kind is null then 'legacy target not present' end,null,(q->>'revision')::int,
        q->>'payload_json',q->>'actor',q->>'idempotency_key',q->>'payload_fingerprint',q->>'source_revision_id',
        case when q->'content_chunk_ids' is not null and q->'content_chunk_ids'<>'null'::jsonb
          then array(select jsonb_array_elements_text(q->'content_chunk_ids')) end);
    end if;
    select coalesce(array_agg(key),'{}') into k from jsonb_object_keys(q) key;
    times:=operation_pick(q,array['available_at','lease_expires_at','created_at','updated_at']);
    insert into operation_property_keys values(n.owner_id,n.id,n.kind,k,times);
  end loop;
end $$;

-- Common identity, revision, timestamps, status and provenance are supplied by
-- the caller from record_versions; these are the typed operation-specific fields.
create view operation_payloads with (security_invoker=true) as
  select c.owner_id,c.id,'research_campaign'::text kind,
    jsonb_build_object('purpose',coalesce(s.purpose,c.purpose),'scope',s.scope,'questions',s.questions,
      'target_idea_id',s.target_idea_id,'allowed_categories',s.allowed_categories,'external_sources',s.external_sources,
      'trial_budget',s.trial_budget,'run_count',s.run_count,
      'expires_at',coalesce(s.expires_at_text,s.expires_at::text),'approved_at',coalesce(s.approved_at_text,s.approved_at::text),
      'authorization_snapshot_id',s.authorization_snapshot_id,'prior_authorization_snapshot_id',s.prior_authorization_snapshot_id,
      'authorization_revision',s.authorization_revision,'aggregate_revision',s.aggregate_revision,
      'authorized',s.authorized,'_internal_transition',s.internal_transition) body
  from campaigns c join lateral (select * from campaign_states s
    where (s.owner_id,s.campaign_id)=(c.owner_id,c.id) order by aggregate_revision desc limit 1) s on true
  union all
  select r.owner_id,r.id,'research_run',jsonb_build_object('campaign_id',r.campaign_id,'model_snapshot',r.model_snapshot,
    'input_snapshot',r.input_snapshot,'results',r.results,'sources',r.sources,'failures',r.failures,
    'transport_retries',r.transport_retries,'authorization_snapshot_id',r.authorization_snapshot_id,
    'authorization_revision',r.authorization_revision,'parent_run_id',r.parent_run_id,'supersedes_id',r.supersedes_id,
    'started_at',coalesce(r.started_at_text,r.started_at::text),
    'finished_at',coalesce(r.finished_at_text,r.finished_at::text),'evidence_ids',
    coalesce((select jsonb_agg(e.evidence_id order by e.position) from run_evidence e
      where (e.owner_id,e.run_id)=(r.owner_id,r.id)),'[]'::jsonb)) from research_runs r
  union all
  select d.owner_id,d.id,'decision',jsonb_build_object('text',d.body,
    'claim_ids',coalesce((select jsonb_agg(target_id order by position) from decision_refs
      where (owner_id,decision_id,target_kind)=(d.owner_id,d.id,'claim')),'[]'::jsonb),
    'report_ids',coalesce((select jsonb_agg(target_id order by position) from decision_refs
      where (owner_id,decision_id,target_kind)=(d.owner_id,d.id,'idea_brief_version')),'[]'::jsonb),
    'experiment_ids',coalesce((select jsonb_agg(target_id order by position) from decision_refs
      where (owner_id,decision_id,target_kind)=(d.owner_id,d.id,'experiment')),'[]'::jsonb)) from decisions d;

create view operation_properties with (security_invoker=true) as
  select k.owner_id,k.id,k.kind,operation_pick(
    case when k.kind='FounderGraphJob' then jsonb_build_object('id',j.job_id,'owner_id',j.owner_id,
      'brief_id',j.brief_id,'idea_lineage_root_id',j.idea_lineage_root_id,'based_on_idea_id',j.based_on_idea_id,
      'state',j.state,'attempt_count',j.attempt_count,'max_attempts',j.max_attempts,'available_at',j.available_at,
      'lease_owner',j.lease_owner,'lease_token',j.lease_token,'lease_expires_at',j.lease_expires_at,
      'last_transition',j.last_transition,'last_lease_token',j.last_lease_token,'last_error_code',j.last_error_code,
      'candidate_manifest_json',j.candidate_manifest_json,'candidate_payloads_json',j.candidate_payloads_json,
      'created_at',j.created_at,'updated_at',j.updated_at)||k.time_strings
    else jsonb_build_object('id',e.event_id,'owner_id',e.owner_id,'operation',e.operation,
      'target_id',e.target_id,'target_type',e.target_type,'revision',e.legacy_revision,
      'payload_json',e.legacy_payload_json,'actor',e.actor,'idempotency_key',e.idempotency_key,
      'payload_fingerprint',e.payload_fingerprint,'source_revision_id',e.legacy_source_revision_id,
      'content_chunk_ids',e.legacy_content_chunk_ids) end,k.keys) p
  from operation_property_keys k left join graph_jobs j on k.kind='FounderGraphJob'
    and (j.owner_id,j.job_id)=(k.owner_id,k.id)
  left join events e on k.kind in ('FounderGraphAudit','FounderGraphHistory')
    and (e.owner_id,e.event_id)=(k.owner_id,k.id);
revoke all on function load_operations(jsonb),operation_pick(jsonb,text[]),operation_validate_keys(jsonb,text[])
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
revoke all on operation_payloads,operation_properties from public,anon,authenticated,service_role,
  nebula_graph_reader,nebula_graph_writer;
commit;
