-- Persist assertions and their ordered references; reading still applies the domain validator.
begin;
set local search_path=pg_catalog,nebula_graph,pg_temp;
create table nebula_graph.relations (
  owner_id text not null, id text not null,
  kind text generated always as ('relation_assertion'::text) stored,
  from_kind text not null, from_id text not null,
  predicate text not null check(predicate in (
    'OWNS','GOVERNED_BY','USES_SKILL','REUSES','ADDRESSES','DERIVED_FROM','EVALUATED_BY',
    'WORKS_AT','HAS_CAPABILITY','CAN_CONTRIBUTE_TO','INTRODUCED_BY','REQUIRES_CAPABILITY',
    'CLASSIFIED_AS','SERVES','COMPETES_WITH','DEPENDS_ON','MERGED_INTO','HAS_REVISION',
    'SUPPORTED_BY','CONTRADICTED_BY','HAS_RUN','PRODUCED','SUPERSEDES','BASED_ON')),
  to_kind text not null, to_id text not null,
  -- NULL preserves the absent legacy field. The reader uses the existing
  -- external_evidence compatibility default and still validates all proof.
  basis text check(basis in ('external_evidence','brief_hypothesis')),
  report_id text, report_revision integer check(report_revision>=1),
  section_no integer check(section_no between 0 and 7),
  quote_start integer, quote_end integer,
  confidence numeric check(confidence between 0 and 1),
  valid_from timestamptz not null, expires_at timestamptz,
  primary key(owner_id,id),
  foreign key(owner_id,kind,id) references record_versions(owner_id,kind,id),
  foreign key(owner_id,from_kind,from_id) references record_versions(owner_id,kind,id),
  foreign key(owner_id,to_kind,to_id) references record_versions(owner_id,kind,id),
  foreign key(owner_id,report_id) references reports(owner_id,id),
  foreign key(owner_id,report_id,section_no) references report_sections(owner_id,report_id,section_no),
  check(from_id<>to_id),
  check(expires_at is null or expires_at>valid_from),
  check(report_id is not null or (report_revision is null and section_no is null)),
  check(coalesce(basis,'external_evidence')<>'brief_hypothesis' or
        (report_id is not null and 'idea' in (from_kind,to_kind))),
  check(coalesce(basis,'external_evidence')='brief_hypothesis' or (report_id is null)=(section_no is null)),
  check((quote_start is null and quote_end is null) or
    (quote_start is not null and quote_end is not null and quote_start>=0 and quote_end>quote_start
     and report_id is not null and report_revision is not null))
);
create table nebula_graph.relation_evidence (
  owner_id text not null, relation_id text not null, evidence_id text not null,
  position integer not null check(position>=0),
  primary key(owner_id,relation_id,evidence_id),
  unique(owner_id,relation_id,position),
  foreign key(owner_id,relation_id) references relations(owner_id,id),
  foreign key(owner_id,evidence_id) references evidence(owner_id,id)
);
create index on nebula_graph.relations(owner_id,from_kind,from_id,predicate);
create index on nebula_graph.relations(owner_id,to_kind,to_id,predicate);
create index on nebula_graph.relations(owner_id,report_id,section_no) where report_id is not null;
create index on nebula_graph.relation_evidence(owner_id,evidence_id);

-- References belong to the immutable assertion version, not a later edit.
create function nebula_graph.check_relation_evidence_insert() returns trigger
language plpgsql set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  if not exists (select from relations r where (r.owner_id,r.id)=(new.owner_id,new.relation_id)
      and (r.xmin=pg_current_xact_id()::xid or exists (
            -- The application writes under SAVEPOINT. Its subtransaction has a separate xmin.
            select from pg_catalog.pg_locks l where l.pid=pg_backend_pid()
              and l.locktype='transactionid' and l.mode='ExclusiveLock' and l.granted
              and l.transactionid=r.xmin)))
  then raise check_violation using message='relation references are immutable'; end if;
  return new;
end $$;
create trigger insert_with_relation before insert on nebula_graph.relation_evidence
  for each row execute function nebula_graph.check_relation_evidence_insert();
revoke all on function nebula_graph.check_relation_evidence_insert()
  from public,anon,authenticated,service_role;

-- Validate references at commit. Currentness, expiry, sharing and proof eligibility
-- remain read-time decisions; an old reference is not permission to disclose it.
create view nebula_graph.relation_bodies with (security_invoker=true) as
  select r.owner_id,r.kind,r.id from relations r
  join record_versions v on (v.owner_id,v.id)=(r.owner_id,r.id)
  left join reports b on (b.owner_id,b.id)=(r.owner_id,r.report_id)
  left join record_versions bv on (bv.owner_id,bv.id)=(b.owner_id,b.id)
  left join report_sections bs on (bs.owner_id,bs.report_id,bs.section_no)=
    (r.owner_id,r.report_id,r.section_no)
  where v.revision>=1 and ((v.revision=1)=(v.prev_id is null))
    and v.status in ('proposed','inferred','confirmed','rejected','retracted','expired','superseded')
    and (v.status not in ('inferred','confirmed') or exists (
      select from relation_evidence e where (e.owner_id,e.relation_id)=(r.owner_id,r.id)))
    and (coalesce(r.basis,'external_evidence')<>'brief_hypothesis' or
      (v.status not in ('inferred','confirmed') and not exists (
        select from relation_evidence e where (e.owner_id,e.relation_id)=(r.owner_id,r.id))))
    and (r.report_revision is null or r.report_revision=bv.revision)
    and (r.report_id is null or exists (
      select from record_versions i join record_versions bi on
        (bi.owner_id,bi.id)=(b.owner_id,b.idea_version_id)
      where i.owner_id=r.owner_id and i.kind='idea' and i.family_id=bi.family_id
        and ((r.from_kind='idea' and i.id=r.from_id) or (r.to_kind='idea' and i.id=r.to_id))))
    and (r.quote_start is null or (b.markdown is not null and r.quote_end<=char_length(b.markdown)))
    and (r.quote_start is null or bs.start_pos is null or
         (r.quote_start>=bs.start_pos and r.quote_end<=bs.end_pos))
    and not exists (select from relation_evidence e
      where (e.owner_id,e.relation_id)=(r.owner_id,r.id) and r.section_no is not null
        and not exists (select from section_evidence se where
          (se.owner_id,se.report_id,se.section_no,se.evidence_id)=
          (r.owner_id,r.report_id,r.section_no,e.evidence_id)));
create or replace view nebula_graph.version_bodies with (security_invoker=true) as
  select * from core_bodies union all select * from source_bodies union all select * from relation_bodies;
select nebula_graph.seal_version_table(t::regclass) from unnest(array['relations','relation_evidence']) t;
revoke all on nebula_graph.relation_bodies from public,anon,authenticated,service_role,
  nebula_graph_reader,nebula_graph_writer;
commit;
