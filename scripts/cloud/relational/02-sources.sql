-- Owner-private source and evidence contracts. Legacy references are preserved without promotion.
begin;
set local search_path=pg_catalog,nebula_graph,pg_temp;
create table nebula_graph.sources (
  owner_id text not null, id text not null,
  kind text generated always as ('source'::text) stored,
  title text not null check (btrim(title)<>''),
  source_kind text not null check (source_kind in ('conversation','document','web','file','note','other')),
  locator text, current_version_id text not null,
  primary key(owner_id,id),
  foreign key(owner_id,kind,id) references record_versions(owner_id,kind,id)
);
create table nebula_graph.source_versions (
  owner_id text not null, id text not null,
  kind text generated always as ('source_revision'::text) stored,
  source_id text not null, locator text, retrieved_at timestamptz not null,
  content text not null, content_hash text not null,
  primary key(owner_id,id), unique(owner_id,source_id,id),
  foreign key(owner_id,kind,id) references record_versions(owner_id,kind,id),
  foreign key(owner_id,source_id) references sources(owner_id,id) deferrable initially deferred,
  check(content_hash=encode(sha256(convert_to(content,'UTF8')),'hex'))
);
alter table nebula_graph.sources add foreign key(owner_id,id,current_version_id)
  references source_versions(owner_id,source_id,id) deferrable initially deferred;
create table nebula_graph.passages (
  owner_id text not null, id text not null,
  kind text generated always as ('content_chunk'::text) stored,
  source_version_id text not null, ordinal integer not null check(ordinal>=0),
  start_pos integer not null check(start_pos>=0), end_pos integer not null check(end_pos>start_pos),
  text_hash text not null check(text_hash ~ '^[a-f0-9]{64}$'),
  excerpt_or_locator text not null check(excerpt_or_locator<>''),
  is_locator boolean not null default false,
  primary key(owner_id,id), unique(owner_id,source_version_id,ordinal),
  unique(owner_id,source_version_id,id),
  foreign key(owner_id,kind,id) references record_versions(owner_id,kind,id),
  foreign key(owner_id,source_version_id) references source_versions(owner_id,id)
);
create table nebula_graph.claims (
  owner_id text not null, id text not null,
  kind text generated always as ('claim'::text) stored,
  text text not null check(btrim(text)<>''),
  claim_type text not null check(claim_type in ('fact','ai_inference','unconfirmed','owner_decision')),
  classification text check(classification=claim_type),
  confidence numeric not null check(confidence between 0 and 1),
  legacy_evidence_ids text[],
  primary key(owner_id,id),
  foreign key(owner_id,kind,id) references record_versions(owner_id,kind,id)
);
create table nebula_graph.evidence (
  owner_id text not null, id text not null,
  kind text generated always as ('evidence'::text) stored,
  claim_id text, source_version_id text, passage_id text,
  material_id text, legacy_chunk_id text, legacy_excerpt text,
  start_pos integer, end_pos integer, content_hash text, locator text,
  polarity text not null check(polarity in ('supports','contradicts','neutral')),
  confidence numeric not null check(confidence between 0 and 1),
  primary key(owner_id,id),
  foreign key(owner_id,kind,id) references record_versions(owner_id,kind,id),
  foreign key(owner_id,claim_id) references claims(owner_id,id),
  foreign key(owner_id,source_version_id) references source_versions(owner_id,id),
  foreign key(owner_id,source_version_id,passage_id) references passages(owner_id,source_version_id,id),
  foreign key(owner_id,source_version_id,legacy_chunk_id) references passages(owner_id,source_version_id,id),
  check(legacy_chunk_id is null or (source_version_id is not null and material_id is null and legacy_excerpt is null)),
  check ((passage_id is not null and claim_id is not null and source_version_id is not null
    and material_id is null and legacy_chunk_id is null and legacy_excerpt is null
    and start_pos is not null and end_pos is not null and start_pos>=0 and end_pos>start_pos
    and content_hash is not null and content_hash ~ '^[a-f0-9]{64}$'
    and locator is not null and locator='chars:'||start_pos||'-'||end_pos)
    or (passage_id is null and (material_id is not null or legacy_chunk_id is not null)
      and (claim_id is not null or source_version_id is not null)
      and start_pos is null and end_pos is null
      and (content_hash is null or content_hash=encode(sha256(convert_to(coalesce(legacy_excerpt,''),'UTF8')),'hex'))))
);
create table nebula_graph.facets (
  owner_id text not null, id text not null,
  kind text generated always as ('facet'::text) stored,
  namespace text not null check(btrim(namespace)<>''),
  value text not null check(btrim(value)<>''),
  -- Python casefold differs from PostgreSQL lower for Unicode. Preserve the
  -- recorded normalized value; verify ASCII here and Unicode at import.
  normalized_value text not null check(btrim(normalized_value)<>''
    and (octet_length(value)<>char_length(value) or normalized_value=lower(btrim(value)))),
  primary key(owner_id,id),
  foreign key(owner_id,kind,id) references record_versions(owner_id,kind,id)
);
create table nebula_graph.section_claims (
  owner_id text not null, report_id text not null, section_no integer not null,
  position integer not null check(position>=0), claim_id text not null,
  primary key(owner_id,report_id,section_no,position),
  foreign key(owner_id,report_id,section_no) references report_sections(owner_id,report_id,section_no),
  foreign key(owner_id,claim_id) references claims(owner_id,id)
);
create table nebula_graph.section_evidence (
  owner_id text not null, report_id text not null, section_no integer not null,
  position integer not null check(position>=0), evidence_id text not null,
  primary key(owner_id,report_id,section_no,position),
  foreign key(owner_id,report_id,section_no) references report_sections(owner_id,report_id,section_no),
  foreign key(owner_id,evidence_id) references evidence(owner_id,id)
);
create index on nebula_graph.passages(owner_id,source_version_id);
create index on nebula_graph.evidence(owner_id,claim_id);
create index on nebula_graph.evidence(owner_id,source_version_id,passage_id);
create index on nebula_graph.facets(owner_id,namespace,normalized_value);
create index on nebula_graph.section_claims(owner_id,claim_id);
create index on nebula_graph.section_evidence(owner_id,evidence_id);

-- Verify the source chain, Unicode offsets and hashes when the version is committed.
create view nebula_graph.source_bodies with (security_invoker=true) as
  select s.owner_id,s.kind,s.id from sources s
    join source_versions sv on (sv.owner_id,sv.source_id,sv.id)=(s.owner_id,s.id,s.current_version_id)
    join record_versions v on (v.owner_id,v.id)=(sv.owner_id,sv.id) and v.is_head
  union all
  select sv.owner_id,sv.kind,sv.id from source_versions sv
    join record_versions v using(owner_id,id) join sources s
      on (s.owner_id,s.id)=(sv.owner_id,sv.source_id)
    where v.family_id=sv.source_id and v.revision>=1
      and (v.prev_id is not null or v.revision=1)
      and (not v.is_head or s.current_version_id=sv.id)
  union all
  select p.owner_id,p.kind,p.id from passages p join source_versions sv
    on (sv.owner_id,sv.id)=(p.owner_id,p.source_version_id)
    where p.end_pos<=char_length(sv.content)
      and p.text_hash=encode(sha256(convert_to(substring(sv.content from p.start_pos+1
        for p.end_pos-p.start_pos),'UTF8')),'hex')
      and (p.is_locator or p.excerpt_or_locator=substring(sv.content from p.start_pos+1
        for p.end_pos-p.start_pos))
  union all
  select c.owner_id,c.kind,c.id from claims c where not exists (
    select from evidence e where e.owner_id=c.owner_id and e.id=any(c.legacy_evidence_ids)
      and e.claim_id is not null and e.claim_id<>c.id)
  union all
  select e.owner_id,e.kind,e.id from evidence e
    left join passages p on (p.owner_id,p.source_version_id,p.id)=(e.owner_id,e.source_version_id,e.passage_id)
    left join source_versions sv on (sv.owner_id,sv.id)=(e.owner_id,e.source_version_id)
    where not exists (select from claims c where c.owner_id=e.owner_id
      and e.id=any(c.legacy_evidence_ids) and e.claim_id is not null and e.claim_id<>c.id)
      and (e.passage_id is null or (e.start_pos>=p.start_pos and e.end_pos<=p.end_pos
      and e.content_hash=encode(sha256(convert_to(substring(sv.content from e.start_pos+1
        for e.end_pos-e.start_pos),'UTF8')),'hex')))
  union all select owner_id,kind,id from facets;
create or replace view nebula_graph.version_bodies with (security_invoker=true) as
  select * from core_bodies union all select * from source_bodies;

select nebula_graph.seal_version_table(t::regclass) from unnest(array[
  'sources','source_versions','passages','claims','evidence','facets','section_claims','section_evidence'
]) t;
revoke all on nebula_graph.source_bodies from public,anon,authenticated,service_role,
  nebula_graph_reader,nebula_graph_writer;
-- A source anchor may advance only its current pointer. Historical content stays immutable.
drop trigger append_only on nebula_graph.sources;
create function nebula_graph.advance_source() returns trigger language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  if tg_op='UPDATE' and (to_jsonb(old)-array['current_version_id','kind'])=
      (to_jsonb(new)-array['current_version_id','kind'])
    and old.current_version_id<>new.current_version_id
    and exists(select from source_versions v join record_versions r using(owner_id,id)
      where v.owner_id=new.owner_id and v.source_id=new.id and v.id=new.current_version_id
        and r.prev_id=old.current_version_id and r.is_head)
  then return new; end if;
  raise check_violation using message='invalid source advance';
end $$;
create trigger append_only before update or delete on nebula_graph.sources
  for each row execute function nebula_graph.advance_source();
revoke all on function nebula_graph.advance_source() from public,anon,authenticated,service_role;
-- Section references are part of the immutable report version, not later edits.
create function nebula_graph.check_section_insert() returns trigger language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  if not exists(select from reports r where r.owner_id=new.owner_id and r.id=new.report_id
                and (r.xmin=pg_current_xact_id()::xid or exists (
            -- The application writes under SAVEPOINT. Its subtransaction has a separate xmin.
            select from pg_catalog.pg_locks l where l.pid=pg_backend_pid()
              and l.locktype='transactionid' and l.mode='ExclusiveLock' and l.granted
              and l.transactionid=r.xmin)))
  then raise check_violation using message='report references are immutable'; end if;
  return new;
end $$;
create trigger initial_section_reference before insert on nebula_graph.section_claims
  for each row execute function nebula_graph.check_section_insert();
create trigger initial_section_reference before insert on nebula_graph.section_evidence
  for each row execute function nebula_graph.check_section_insert();
revoke all on function nebula_graph.check_section_insert() from public,anon,authenticated,service_role;
commit;
