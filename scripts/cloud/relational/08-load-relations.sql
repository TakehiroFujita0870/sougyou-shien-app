-- Owner-private migration adapter. Domain authorization remains a read-time check.
begin;
set local search_path=pg_catalog,nebula_graph,pg_temp;
alter table nebula_graph.relations
  add column provenance_id text,
  add column valid_from_text text check(valid_from_text is null or valid_from_text::timestamptz=valid_from),
  add column expires_at_text text check(
    (expires_at_text is null and expires_at is null) or
    (expires_at_text is null or expires_at_text::timestamptz=expires_at));

create function nebula_graph.load_relations(batch jsonb) returns void
language plpgsql security invoker set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  if jsonb_typeof(batch) is distinct from 'array' then
    raise check_violation using message='invalid relation batch';
  end if;
  if exists (
    select from jsonb_to_recordset(batch) as n(owner_id text,id text,kind text,p jsonb,v jsonb)
    left join record_versions r on (r.owner_id,r.id,r.kind)=(n.owner_id,n.id,n.kind)
    where n.kind='relation_assertion' and
      (r.id is null or n.v->>'assertion_family_id' is distinct from r.family_id
       or (n.v ? 'evidence_ids' and jsonb_typeof(n.v->'evidence_ids') not in ('array','null')))
  ) then raise check_violation using message='invalid relation metadata'; end if;

  insert into relations(owner_id,id,from_kind,from_id,predicate,to_kind,to_id,basis,
    report_id,report_revision,section_no,quote_start,quote_end,confidence,
    valid_from,expires_at,provenance_id,valid_from_text,expires_at_text)
  select n.owner_id,n.id,n.v->>'source_kind',n.v->>'source_id',n.v->>'predicate',
    n.v->>'target_kind',n.v->>'target_id',n.v->>'basis',n.v->>'based_on_brief_id',
    (n.v->>'based_on_brief_revision')::integer,(n.v->>'based_on_brief_section_index')::integer,
    (n.v->>'based_on_brief_quote_start')::integer,(n.v->>'based_on_brief_quote_end')::integer,
    (n.v->>'confidence')::double precision,(n.v->>'valid_from')::timestamptz,
    (n.v->>'expires_at')::timestamptz,n.v->>'provenance_id',n.v->>'valid_from',n.v->>'expires_at'
  from jsonb_to_recordset(batch) as n(owner_id text,id text,kind text,p jsonb,v jsonb)
  where n.kind='relation_assertion';

  insert into relation_evidence(owner_id,relation_id,evidence_id,position)
  select n.owner_id,n.id,e.id,(e.ordinality-1)::integer
  from jsonb_to_recordset(batch) as n(owner_id text,id text,kind text,p jsonb,v jsonb)
  cross join lateral jsonb_array_elements_text(
    coalesce(nullif(n.v->'evidence_ids','null'::jsonb),'[]'::jsonb)) with ordinality e(id,ordinality)
  where n.kind='relation_assertion';
end $$;
revoke all on function nebula_graph.load_relations(jsonb)
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;

create view nebula_graph.relation_payloads with (security_invoker=true) as
  select r.owner_id,r.id,r.kind,jsonb_build_object(
    'source_kind',r.from_kind,'source_id',r.from_id,'predicate',r.predicate,
    'target_kind',r.to_kind,'target_id',r.to_id,'assertion_family_id',v.family_id,
    'basis',r.basis,'confidence',r.confidence,'provenance_id',r.provenance_id,
    'valid_from',coalesce(r.valid_from_text,to_jsonb(r.valid_from)#>>'{}'),
    'expires_at',coalesce(r.expires_at_text,to_jsonb(r.expires_at)#>>'{}'),
    'based_on_brief_id',r.report_id,'based_on_brief_revision',r.report_revision,
    'based_on_brief_section_index',r.section_no,'based_on_brief_quote_start',r.quote_start,
    'based_on_brief_quote_end',r.quote_end,
    'evidence_ids',coalesce((select jsonb_agg(e.evidence_id order by e.position)
      from relation_evidence e where (e.owner_id,e.relation_id)=(r.owner_id,r.id)),'[]'::jsonb)
  ) as body
  from relations r join record_versions v using(owner_id,id);
revoke all on nebula_graph.relation_payloads
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
commit;
