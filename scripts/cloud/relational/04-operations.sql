-- Additive private operational history. No runtime grants or production writes.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;

-- Campaign IDs remain stable across approval, revocation and scope transitions.
create table campaigns (
  owner_id text not null, id text not null,
  kind text generated always as ('research_campaign'::text) stored,
  purpose text not null check (btrim(purpose)<>''),
  primary key(owner_id,id),
  foreign key(owner_id,kind,id) references record_versions(owner_id,kind,id)
);
create table campaign_states (
  owner_id text not null, campaign_id text not null,
  aggregate_revision integer not null check(aggregate_revision>=0),
  authorization_revision integer not null check(authorization_revision>=0),
  status text not null, authorized boolean not null,
  trial_budget integer not null check(trial_budget>=1),
  run_count integer not null check(run_count between 0 and trial_budget),
  expires_at timestamptz, approved_at timestamptz,
  authorization_snapshot_id text, prior_authorization_snapshot_id text,
  target_idea_id text, scope jsonb not null,
  questions text[] not null default '{}', allowed_categories text[] not null default '{}',
  external_sources text[] not null default '{}',
  recorded_at timestamptz not null default now(),
  primary key(owner_id,campaign_id,aggregate_revision),
  foreign key(owner_id,campaign_id) references campaigns(owner_id,id),
  foreign key(owner_id,target_idea_id) references ideas(owner_id,id),
  check(not authorized or (status in ('approved','running','partial','failed') and approved_at is not null
    and expires_at is not null and expires_at>approved_at
    and authorization_snapshot_id is not null and authorization_revision>=1)),
  check(status<>'approved' or authorized),
  check(status not in ('revoked','pending_approval','cancelled') or not authorized)
);
create index campaign_authorization_snapshot on campaign_states
  (owner_id,campaign_id,authorization_snapshot_id,authorization_revision)
  where authorization_snapshot_id is not null and authorized;
create index campaign_target on campaign_states(owner_id,target_idea_id) where target_idea_id is not null;
-- Resolve authority from the newest aggregate state, including revocation.
create view current_campaign_states with (security_invoker=true) as
  select distinct on (owner_id,campaign_id) * from campaign_states
  order by owner_id,campaign_id,aggregate_revision desc;
create function check_campaign_snapshot() returns trigger language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  -- Check both neighbours even when historical states arrive out of order.
  if exists (select from (
    select s.*,lag(status) over w previous_status,
      lag(authorization_revision) over w previous_revision,
      lag(authorization_snapshot_id) over w previous_snapshot
    from campaign_states s where s.owner_id=new.owner_id and s.campaign_id=new.campaign_id
    window w as (order by aggregate_revision)
  ) chain where authorization_revision<previous_revision
    or (authorized and previous_status in ('revoked','cancelled'))
    or (previous_snapshot is not null and authorization_revision=previous_revision
        and authorization_snapshot_id is distinct from previous_snapshot))
  then raise check_violation using message='invalid authorization transition'; end if;
  if new.authorized and exists (
    select from campaign_states s where s.owner_id=new.owner_id and s.campaign_id=new.campaign_id
      and s.authorized and s.authorization_snapshot_id=new.authorization_snapshot_id
      and (s.authorization_revision,s.scope,s.target_idea_id,s.allowed_categories,s.expires_at,
           s.approved_at,s.questions,s.trial_budget,s.external_sources)
          is distinct from
          (new.authorization_revision,new.scope,new.target_idea_id,new.allowed_categories,new.expires_at,
           new.approved_at,new.questions,new.trial_budget,new.external_sources)
  ) then raise check_violation using message='conflicting campaign authorization snapshot'; end if;
  return null;
end $$;
create constraint trigger campaign_snapshot_consistency after insert on campaign_states
  deferrable initially deferred for each row execute function check_campaign_snapshot();

-- A run may lack an authorization snapshot in old records. Never invent one.
create table research_runs (
  owner_id text not null, id text not null,
  kind text generated always as ('research_run'::text) stored,
  campaign_id text not null, model_snapshot text not null check(btrim(model_snapshot)<>''),
  input_snapshot jsonb not null check(jsonb_typeof(input_snapshot)='object'),
  results jsonb not null check(jsonb_typeof(results)='object'),
  sources text[] not null default '{}', failures text[] not null default '{}',
  transport_retries jsonb not null default '[]' check(jsonb_typeof(transport_retries)='array'),
  authorization_snapshot_id text, authorization_revision integer check(authorization_revision>=1),
  parent_run_id text, supersedes_id text, started_at timestamptz, finished_at timestamptz,
  status text not null,
  primary key(owner_id,id), unique(owner_id,campaign_id,id),
  foreign key(owner_id,kind,id) references record_versions(owner_id,kind,id),
  foreign key(owner_id,campaign_id) references campaigns(owner_id,id),
  foreign key(owner_id,campaign_id,parent_run_id) references research_runs(owner_id,campaign_id,id)
    deferrable initially deferred,
  foreign key(owner_id,campaign_id,supersedes_id) references research_runs(owner_id,campaign_id,id)
    deferrable initially deferred,
  check(parent_run_id is distinct from id and supersedes_id is distinct from id),
  check((authorization_snapshot_id is null)=(authorization_revision is null)),
  check(status<>'running' or started_at is not null),
  check(status not in ('completed','partial','failed','cancelled','expired','revoked') or finished_at is not null),
  check(finished_at is null or started_at is null or finished_at>=started_at)
);
create index run_campaign on research_runs(owner_id,campaign_id);
create index run_parent on research_runs(owner_id,campaign_id,parent_run_id) where parent_run_id is not null;
create index run_previous on research_runs(owner_id,campaign_id,supersedes_id) where supersedes_id is not null;
create function check_run_authorization() returns trigger language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  if new.authorization_snapshot_id is not null and not exists (
    select from campaign_states s where (s.owner_id,s.campaign_id,s.authorization_snapshot_id,s.authorization_revision)=
      (new.owner_id,new.campaign_id,new.authorization_snapshot_id,new.authorization_revision) and s.authorized
  ) then raise check_violation using message='unknown campaign authorization snapshot'; end if;
  return null;
end $$;
create constraint trigger run_authorization_reference after insert on research_runs
  deferrable initially deferred for each row execute function check_run_authorization();
create table run_evidence (
  owner_id text not null, run_id text not null, position integer not null check(position>=0),
  evidence_id text not null, evidence_kind text generated always as ('evidence'::text) stored,
  primary key(owner_id,run_id,position),
  foreign key(owner_id,run_id) references research_runs(owner_id,id),
  foreign key(owner_id,evidence_kind,evidence_id) references record_versions(owner_id,kind,id)
);
create table decisions (
  owner_id text not null, id text not null,
  kind text generated always as ('decision'::text) stored,
  body text not null check(btrim(body)<>''), primary key(owner_id,id),
  foreign key(owner_id,kind,id) references record_versions(owner_id,kind,id)
);
create table decision_refs (
  owner_id text not null, decision_id text not null,
  target_kind text not null check(target_kind in ('claim','idea_brief_version','experiment')),
  target_id text not null, position integer not null check(position>=0),
  primary key(owner_id,decision_id,target_kind,position),
  foreign key(owner_id,decision_id) references decisions(owner_id,id),
  foreign key(owner_id,target_kind,target_id) references record_versions(owner_id,kind,id)
);

-- References belong to the immutable parent version, not a later edit.
create function check_operation_ref_insert() returns trigger language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  if tg_table_name='run_evidence' then
    if not exists (select from research_runs r where (r.owner_id,r.id)=(new.owner_id,new.run_id)
                   and (r.xmin=pg_current_xact_id()::xid or exists (
            -- The application writes under SAVEPOINT. Its subtransaction has a separate xmin.
            select from pg_catalog.pg_locks l where l.pid=pg_backend_pid()
              and l.locktype='transactionid' and l.mode='ExclusiveLock' and l.granted
              and l.transactionid=r.xmin)))
    then raise check_violation using message='run references must be inserted with the run'; end if;
  else
    if not exists (select from decisions d where (d.owner_id,d.id)=(new.owner_id,new.decision_id)
                   and (d.xmin=pg_current_xact_id()::xid or exists (
            -- The application writes under SAVEPOINT. Its subtransaction has a separate xmin.
            select from pg_catalog.pg_locks l where l.pid=pg_backend_pid()
              and l.locktype='transactionid' and l.mode='ExclusiveLock' and l.granted
              and l.transactionid=d.xmin)))
    then raise check_violation using message='decision references must be inserted with the decision'; end if;
  end if;
  return new;
end $$;
create trigger run_ref_insert before insert on run_evidence for each row execute function check_operation_ref_insert();
create trigger decision_ref_insert before insert on decision_refs for each row execute function check_operation_ref_insert();
create index run_evidence_target on run_evidence(owner_id,evidence_id);
create index decision_ref_target on decision_refs(owner_id,target_kind,target_id);

-- Mutable queue state is not a business relation or a versioned knowledge record.
create table graph_jobs (
  owner_id text not null, job_id text not null, brief_id text not null,
  idea_lineage_root_id text not null, based_on_idea_id text not null,
  state text not null check(state in ('pending','leased','succeeded','failed','superseded')),
  attempt_count integer not null check(attempt_count>=0),
  max_attempts integer not null check(max_attempts>=1 and attempt_count<=max_attempts),
  available_at timestamptz not null, lease_owner text, lease_token text, lease_expires_at timestamptz,
  last_transition text, last_lease_token text, last_error_code text,
  candidate_ids text[], candidate_payload_persisted boolean not null default false,
  -- Legacy fields are canonical JSON strings, not native JSON values. Preserve their bytes.
  candidate_manifest_json text, candidate_payloads_json text,
  created_at timestamptz not null, updated_at timestamptz not null,
  primary key(owner_id,job_id), unique(owner_id,brief_id),
  foreign key(owner_id,brief_id) references reports(owner_id,id),
  foreign key(owner_id,idea_lineage_root_id) references ideas(owner_id,id),
  foreign key(owner_id,based_on_idea_id) references ideas(owner_id,id),
  check((state='leased' and lease_owner is not null and lease_token is not null and lease_expires_at is not null)
     or (state<>'leased' and lease_owner is null and lease_token is null and lease_expires_at is null)),
  check((candidate_ids is null)=(candidate_manifest_json is null)),
  check(candidate_manifest_json is null or candidate_manifest_json::jsonb=to_jsonb(candidate_ids)),
  check(candidate_payload_persisted=(candidate_payloads_json is not null)),
  check(candidate_payloads_json is null or (candidate_ids is not null
    and octet_length(candidate_payloads_json)<=65536 and jsonb_typeof(candidate_payloads_json::jsonb)='object')),
  check(updated_at>=created_at)
);
create index graph_job_due on graph_jobs(owner_id,state,available_at);
create index graph_job_lineage on graph_jobs(owner_id,idea_lineage_root_id);
create index graph_job_idea on graph_jobs(owner_id,based_on_idea_id);
create function check_job_target() returns trigger language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp as $$
declare payload jsonb; ids text[]; report_revision integer;
begin
  if not exists (select from reports r join record_versions i
      on (i.owner_id,i.id)=(r.owner_id,r.idea_version_id)
      join record_versions root on (root.owner_id,root.id)=(i.owner_id,new.idea_lineage_root_id)
      where (r.owner_id,r.id,r.idea_version_id)=(new.owner_id,new.brief_id,new.based_on_idea_id)
        and i.family_id=root.family_id and root.prev_id is null)
  then raise check_violation using message='job report and idea lineage mismatch'; end if;
  if new.candidate_payloads_json is not null then
    payload := new.candidate_payloads_json::jsonb;
    if jsonb_typeof(payload->'candidates') is distinct from 'array' then
      raise check_violation using message='invalid job candidate payload'; end if;
    select coalesce(array_agg(c.value->>'candidate_id' order by c.ordinality),'{}'::text[])
      into ids from jsonb_array_elements(payload->'candidates') with ordinality c;
    select revision into report_revision from record_versions where owner_id=new.owner_id and id=new.brief_id;
    if ids is distinct from new.candidate_ids or payload->>'version' is distinct from '1'
      or payload->>'brief_id' is distinct from new.brief_id
      or payload->>'idea_id' is distinct from new.based_on_idea_id
      or payload->>'brief_revision' is distinct from report_revision::text
      or coalesce(payload->>'brief_markdown_sha256','') !~ '^[0-9a-f]{64}$'
    then raise check_violation using message='job candidate payload mismatch'; end if;
  end if;
  return null;
end $$;
create function keep_job_identity() returns trigger language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  if (new.owner_id,new.job_id,new.brief_id,new.idea_lineage_root_id,new.based_on_idea_id,new.created_at)
      is distinct from (old.owner_id,old.job_id,old.brief_id,old.idea_lineage_root_id,old.based_on_idea_id,old.created_at)
    or (old.candidate_manifest_json is not null and new.candidate_manifest_json is distinct from old.candidate_manifest_json)
    or (old.candidate_payloads_json is not null and new.candidate_payloads_json is distinct from old.candidate_payloads_json)
  then raise check_violation using message='job identity or prepared candidates changed'; end if;
  return new;
end $$;
create trigger job_identity before update on graph_jobs for each row execute function keep_job_identity();
create constraint trigger job_target after insert or update on graph_jobs
  deferrable initially deferred for each row execute function check_job_target();

-- Audit events carry metadata only. Legacy history has a separate origin and ID.
create table events (
  owner_id text not null, event_id text not null,
  origin text not null check(origin in ('audit','legacy_audit','legacy_history')),
  operation text not null check(btrim(operation)<>''), target_kind text, target_type text, target_id text not null,
  target_resolution text not null default 'resolved'
    check(target_resolution in ('resolved','legacy_deleted','legacy_unknown')),
  resolution_reason text,
  previous_id text, next_id text, occurred_at timestamptz,
  legacy_revision integer check(legacy_revision>=0), legacy_payload_json text,
  actor text, idempotency_key text, payload_fingerprint text,
  primary key(owner_id,event_id),
  foreign key(owner_id,target_kind,target_id) references record_versions(owner_id,kind,id),
  foreign key(owner_id,target_kind,previous_id) references record_versions(owner_id,kind,id),
  foreign key(owner_id,target_kind,next_id) references record_versions(owner_id,kind,id),
  check(payload_fingerprint is null or payload_fingerprint ~ '^[0-9a-f]{64}$'),
  check((target_resolution='resolved' and target_kind is not null) or
    (origin in ('legacy_audit','legacy_history') and target_resolution<>'resolved'
      and target_kind is null and previous_id is null and next_id is null and resolution_reason is not null)),
  check(origin<>'audit' or (target_resolution='resolved' and occurred_at is not null)),
  check(origin<>'legacy_audit' or target_type is not null),
  check(origin='legacy_history' or legacy_payload_json is null)
);
create index event_target on events(owner_id,target_kind,target_id,occurred_at);
create index event_previous on events(owner_id,target_kind,previous_id) where previous_id is not null;
create index event_next on events(owner_id,target_kind,next_id) where next_id is not null;

create view operation_bodies with (security_invoker=true) as
  select owner_id,kind,id from campaigns
  union all select owner_id,kind,id from research_runs
  union all select owner_id,kind,id from decisions;
create or replace view version_bodies with (security_invoker=true) as
  select * from core_bodies union all select * from source_bodies
  union all select * from relation_bodies union all select * from operation_bodies;
revoke all on operation_bodies from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
revoke all on current_campaign_states from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
revoke all on function check_campaign_snapshot(),check_run_authorization(),check_job_target(),
  check_operation_ref_insert(),keep_job_identity()
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
select seal_version_table(t::regclass) from unnest(array[
  'campaigns','campaign_states','research_runs','run_evidence','decisions','decision_refs','events'
]) t;
-- Queue state is mutable only by the future owner-bound command boundary.
alter table graph_jobs enable row level security;
revoke all on graph_jobs from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
commit;
