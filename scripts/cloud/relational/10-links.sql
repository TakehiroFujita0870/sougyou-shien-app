-- Compatibility witnesses only. Business relationships live in typed tables.
begin;
set local search_path=pg_catalog,nebula_graph,pg_temp;
create view nebula_graph.typed_link_targets with (security_invoker=true) as
  select owner_id,'ASSERTS_FROM'::text kind,id from_id,from_id to_id from relations
  union all select owner_id,'ASSERTS_TO',id,to_id from relations
  union all select owner_id,'EVIDENCED_BY',relation_id,evidence_id from relation_evidence
  union all select owner_id,'CURRENT_SOURCE_REVISION',id,current_version_id from sources
  union all select owner_id,'HAS_SOURCE_REVISION',source_id,id from source_versions
  union all select owner_id,'HAS_CHUNK',source_version_id,id from passages
  union all select owner_id,'EVIDENCE_FROM',id,coalesce(passage_id,legacy_chunk_id)
    from evidence where coalesce(passage_id,legacy_chunk_id) is not null
  union all select owner_id,'SUPERSEDES',id,prev_id from record_versions where prev_id is not null
  union all select owner_id,'BASED_ON',id,idea_version_id from reports
  union all select owner_id,'HAS_REVISION',idea_version_id,id from reports
  union all select owner_id,'HAS_RUN',campaign_id,id from research_runs;

-- Preserve the existence and original identity of each observed link, and
-- only the supported property keys. Absence of a witness never creates a link.
create table nebula_graph.link_witnesses (
  owner_id text not null, witness_id bigint generated always as identity,
  kind text not null check(kind in ('ASSERTS_FROM','ASSERTS_TO','EVIDENCED_BY',
    'CURRENT_SOURCE_REVISION','HAS_SOURCE_REVISION','HAS_CHUNK','EVIDENCE_FROM',
    'SUPERSEDES','BASED_ON','HAS_REVISION','HAS_RUN')),
  from_id text not null, to_id text not null, element_id text,
  property_id text, property_owner text, has_id boolean not null, has_owner boolean not null,
  primary key(owner_id,witness_id), unique(owner_id,element_id),
  foreign key(owner_id,from_id) references record_versions(owner_id,id),
  foreign key(owner_id,to_id) references record_versions(owner_id,id),
  check(not has_owner or property_owner is not distinct from owner_id),
  check(has_id or property_id is null), check(has_owner or property_owner is null)
);
create index on nebula_graph.link_witnesses(owner_id,kind,from_id,to_id);
create function nebula_graph.check_link_witness() returns trigger language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  if not exists (select from typed_link_targets t where
      (t.owner_id,t.kind,t.from_id,t.to_id)=(new.owner_id,new.kind,new.from_id,new.to_id))
  then raise check_violation using message='link has no typed reference'; end if;
  return null;
end $$;
create constraint trigger typed_reference after insert on nebula_graph.link_witnesses
  deferrable initially deferred for each row execute function nebula_graph.check_link_witness();
create function nebula_graph.load_links(batch jsonb) returns void language plpgsql security invoker
set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  if jsonb_typeof(batch) is distinct from 'array' then
    raise check_violation using message='invalid link batch'; end if;
  if exists (select from jsonb_to_recordset(batch)
    as n(owner_id text,id text,kind text,from_id text,to_id text,element_id text,p jsonb)
    where jsonb_typeof(n.p) is distinct from 'object'
      or (n.p - array['id','owner_id']) <> '{}'::jsonb
      or (n.p ? 'id' and jsonb_typeof(n.p->'id') not in ('string','null'))
      or (n.p ? 'owner_id' and jsonb_typeof(n.p->'owner_id') is distinct from 'string')
      or n.id is distinct from n.p->>'id'
      or (n.p ? 'owner_id' and n.p->>'owner_id' is distinct from n.owner_id))
  then raise check_violation using message='invalid link properties'; end if;
  insert into link_witnesses(owner_id,kind,from_id,to_id,element_id,property_id,property_owner,has_id,has_owner)
    select owner_id,kind,from_id,to_id,element_id,p->>'id',p->>'owner_id',p ? 'id',p ? 'owner_id'
    from jsonb_to_recordset(batch)
      as n(owner_id text,id text,kind text,from_id text,to_id text,element_id text,p jsonb);
end $$;
create view nebula_graph.link_projection with (security_invoker=true) as
  select owner_id,property_id as id,kind,from_id,to_id,element_id,
    (case when has_id then jsonb_build_object('id',property_id) else '{}'::jsonb end) ||
    (case when has_owner then jsonb_build_object('owner_id',property_owner) else '{}'::jsonb end) as p
  from nebula_graph.link_witnesses w
  where exists (select from nebula_graph.typed_link_targets t
    where (t.owner_id,t.kind,t.from_id,t.to_id)=(w.owner_id,w.kind,w.from_id,w.to_id));
select nebula_graph.seal_version_table('nebula_graph.link_witnesses'::regclass);
revoke all on nebula_graph.typed_link_targets,nebula_graph.link_projection
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
revoke all on function nebula_graph.check_link_witness(),nebula_graph.load_links(jsonb)
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
commit;
