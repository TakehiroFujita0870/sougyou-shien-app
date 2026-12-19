-- Synthetic round trip of operation records and legacy operational metadata.
insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
values ('owner-mvp','idea-r4','idea','idea-r4',0,'draft',now()),
       ('owner-mvp','report-r4','idea_brief_version','idea-r4',1,null,now());
insert into ideas(owner_id,id,title) values ('owner-mvp','idea-r4','合成案');
insert into reports(owner_id,id,idea_version_id,change_reason) values ('owner-mvp','report-r4','idea-r4','initial');
insert into report_sections(owner_id,report_id,section_no)
  select 'owner-mvp','report-r4',n from generate_series(0,7) n;
insert into record_versions(owner_id,id,kind,family_id,status,created_at)
values ('owner-mvp','campaign-r4','research_campaign','campaign-r4','approved',now()),
       ('owner-mvp','run-prev-r4','research_run','run-prev-r4','pending',now()),
       ('owner-mvp','run-r4','research_run','run-r4','pending',now()),
       ('owner-mvp','decision-r4','decision','decision-r4','active',now());
select nebula_graph.load_operations($batch$[
  {"owner_id":"owner-mvp","id":"campaign-r4","kind":"research_campaign",
   "p":{"id":"campaign-r4","owner_id":"owner-mvp","node_type":"research_campaign"},
   "v":{"id":"campaign-r4","owner_id":"owner-mvp","created_at":"2029-12-31T00:00:00.020000+09:00",
        "purpose":"合成","scope":{},"questions":[],
        "allowed_categories":[],"external_sources":[],"trial_budget":2,"run_count":0,
        "status":"approved","authorized":true,"expires_at":"2030-01-02T00:00:00.020000+09:00",
        "approved_at":"2030-01-01T00:00:00.020000+09:00","authorization_snapshot_id":"auth-r4",
        "authorization_revision":1,"aggregate_revision":1,"_internal_transition":false}},
  {"owner_id":"owner-mvp","id":"run-prev-r4","kind":"research_run",
   "p":{"id":"run-prev-r4","owner_id":"owner-mvp","node_type":"research_run"},
   "v":{"id":"run-prev-r4","owner_id":"owner-mvp","campaign_id":"campaign-r4",
        "model_snapshot":"synthetic","input_snapshot":{},"results":{},"sources":[],
        "evidence_ids":[],"failures":[],"status":"pending","started_at":"2030-01-01T00:00:00.020000Z"}},
  {"owner_id":"owner-mvp","id":"run-r4","kind":"research_run",
   "p":{"id":"run-r4","owner_id":"owner-mvp","node_type":"research_run"},
   "v":{"id":"run-r4","owner_id":"owner-mvp","campaign_id":"campaign-r4",
        "supersedes_id":"run-prev-r4","model_snapshot":"synthetic","input_snapshot":{},"results":{},"sources":[],
        "evidence_ids":[],"failures":[],"status":"pending","started_at":"2030-01-01T00:00:00.020000Z"}},
  {"owner_id":"owner-mvp","id":"decision-r4","kind":"decision",
   "p":{"id":"decision-r4","owner_id":"owner-mvp","node_type":"decision"},
   "v":{"id":"decision-r4","owner_id":"owner-mvp","text":"合成判断","claim_ids":[],
        "report_ids":[],"experiment_ids":[],"status":"active"}},
  {"owner_id":"owner-mvp","id":"audit-r4","kind":"FounderGraphAudit",
   "p":{"id":"audit-r4","owner_id":"owner-mvp","operation":"edit","target_type":"idea",
        "target_id":"missing","idempotency_key":"key-r4","source_revision_id":"source-rev-old",
        "content_chunk_ids":["chunk-old-1","chunk-old-2"]},"v":null},
  {"owner_id":"owner-mvp","id":"history-r4","kind":"FounderGraphHistory",
   "p":{"id":"history-r4","owner_id":"owner-mvp","target_id":"missing","revision":0,
        "payload_json":"{\"old\":true}"},"v":{"old":true}},
  {"owner_id":"owner-mvp","id":"campaign-history-r4","kind":"FounderGraphHistory",
   "p":{"id":"campaign-history-r4","owner_id":"owner-mvp","target_id":"campaign-r4","revision":0,
        "payload_json":"{\"legacy\":0}"},
   "v":{"id":"campaign-r4","owner_id":"owner-mvp","purpose":"合成","scope":{},"questions":[],
        "allowed_categories":[],"external_sources":[],"trial_budget":2,"run_count":0,"status":"pending_approval",
        "authorized":false,"authorization_revision":0,"aggregate_revision":0,"_internal_transition":false}},
  {"owner_id":"owner-mvp","id":"campaign-ref-r4","kind":"FounderGraphHistory",
   "p":{"id":"campaign-ref-r4","owner_id":"owner-mvp","target_id":"campaign-r4","revision":0,
        "payload_json":"{\"id\":\"campaign-r4\",\"node_type\":\"research_campaign\",\"revision\":0}"},
   "v":{"id":"campaign-r4","node_type":"research_campaign","revision":0}},
  {"owner_id":"owner-mvp","id":"job-r4","kind":"FounderGraphJob",
   "p":{"id":"job-r4","owner_id":"owner-mvp","brief_id":"report-r4","idea_lineage_root_id":"idea-r4",
        "based_on_idea_id":"idea-r4","state":"pending","attempt_count":0,"max_attempts":3,
        "available_at":"2030-01-01T00:00:00.020000+09:00","created_at":"2030-01-01T00:00:00.020000+09:00",
        "updated_at":"2030-01-01T00:00:00.020000+09:00","candidate_manifest_json":"[]"},"v":null}
]$batch$::jsonb);
set constraints all immediate;
do $$ begin
  if (select body->>'purpose' from operation_payloads where id='campaign-r4') <> '合成'
    or (select body->>'supersedes_id' from operation_payloads where id='run-r4') is distinct from 'run-prev-r4'
    or (select body->>'model_snapshot' from operation_payloads where id='run-r4') <> 'synthetic'
    or (select body->>'text' from operation_payloads where id='decision-r4') <> '合成判断'
    or (select p->>'target_id' from operation_properties where id='audit-r4') <> 'missing'
    or (select p->>'payload_json' from operation_properties where id='history-r4') <> '{"old":true}'
    or (select p->>'candidate_manifest_json' from operation_properties where id='job-r4') <> '[]'
    or (select count(*) from campaign_states where campaign_id='campaign-r4') <> 2
    or (select aggregate_revision from current_campaign_states where campaign_id='campaign-r4') <> 1
    or (select body->>'expires_at' from operation_payloads where id='campaign-r4') <> '2030-01-02T00:00:00.020000+09:00'
    or (select body->>'started_at' from operation_payloads where id='run-r4') <> '2030-01-01T00:00:00.020000Z'
    or (select p->>'available_at' from operation_properties where id='job-r4') <> '2030-01-01T00:00:00.020000+09:00'
    or (select p->>'owner_id' from operation_properties where id='job-r4') <> 'owner-mvp'
    or not exists (select from events where event_id='campaign-ref-r4' and target_id='campaign-r4'
      and origin='legacy_history' and target_kind='research_campaign')
    or (select p from operation_properties where id='audit-r4') is distinct from
      '{"id":"audit-r4","owner_id":"owner-mvp","operation":"edit","target_type":"idea","target_id":"missing","idempotency_key":"key-r4","source_revision_id":"source-rev-old","content_chunk_ids":["chunk-old-1","chunk-old-2"]}'::jsonb
    or (select p from operation_properties where id='history-r4') is distinct from
      '{"id":"history-r4","owner_id":"owner-mvp","target_id":"missing","revision":0,"payload_json":"{\"old\":true}"}'::jsonb
    or (select p from operation_properties where id='job-r4') is distinct from
      '{"id":"job-r4","owner_id":"owner-mvp","brief_id":"report-r4","idea_lineage_root_id":"idea-r4",
        "based_on_idea_id":"idea-r4","state":"pending","attempt_count":0,"max_attempts":3,
        "available_at":"2030-01-01T00:00:00.020000+09:00","created_at":"2030-01-01T00:00:00.020000+09:00",
        "updated_at":"2030-01-01T00:00:00.020000+09:00","candidate_manifest_json":"[]"}'::jsonb
  then raise exception 'operation round trip mismatch'; end if;
end $$;
set constraints all deferred;
do $$ begin
  if exists (select from pg_class c cross join pg_roles r
    where c.relnamespace='nebula_graph'::regnamespace
      and c.relname in ('operation_payloads','operation_properties','operation_property_keys')
      and r.rolname in ('anon','authenticated','service_role','nebula_graph_reader','nebula_graph_writer')
      and has_table_privilege(r.oid,c.oid,'select,insert,update,delete'))
  then raise exception 'operation import privilege leak'; end if;
end $$;
select pg_temp.reject($q$select nebula_graph.load_operations('[{"owner_id":"owner-mvp","id":"run-r4",
  "kind":"research_run","p":{},"v":{"custom_legacy":"unknown"}}]')$q$,'23514');
select pg_temp.reject($q$select nebula_graph.load_operations('[{"owner_id":"owner-mvp","id":"bad-ref",
  "kind":"FounderGraphHistory","p":{"id":"bad-ref","owner_id":"owner-mvp","target_id":"campaign-r4",
    "revision":0,"payload_json":"{}"},"v":{"id":"other-0","node_type":"research_campaign","revision":0}}]')$q$,'23514');
select pg_temp.reject($q$select nebula_graph.load_operations('[{"owner_id":"owner-mvp","id":"bad-audit",
  "kind":"FounderGraphAudit","p":{"id":"bad-audit","owner_id":"owner-mvp","target_id":"missing",
    "target_type":"idea","operation":"edit","content_chunk_ids":[1]},"v":null}]')$q$,'23514');
