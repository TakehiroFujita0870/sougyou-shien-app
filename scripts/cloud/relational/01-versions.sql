-- Additive, owner-private storage. No runtime grants or changes to current readers.
begin;
set local search_path = pg_catalog, nebula_graph, pg_temp;

create table nebula_graph.record_versions (
  owner_id text not null check (length(owner_id) between 1 and 128),
  id text not null check (length(id) between 1 and 512),
  kind text not null,
  family_id text not null check (length(family_id) between 1 and 512),
  revision integer check (revision >= 0),
  prev_id text,
  is_head boolean not null default true,
  status text,
  egress_policy text not null default 'local_only'
    check (egress_policy in ('local_only','shareable','explicit')),
  created_at timestamptz,
  updated_at timestamptz,
  provenance jsonb check (jsonb_typeof(provenance)='object'),
  primary key (owner_id,id),
  unique (owner_id,kind,id),
  unique (owner_id,kind,family_id,id),
  unique nulls not distinct (owner_id,kind,family_id,revision),
  foreign key (owner_id,kind,family_id,prev_id)
    references record_versions(owner_id,kind,family_id,id) deferrable initially deferred,
  check (prev_id is null or (prev_id<>id and revision is not null)),
  check (kind not in ('idea','asset','person','idea_brief_version') or
    (created_at is not null and revision is not null
     and (kind='idea_brief_version' or status is not null)
     and (kind<>'idea_brief_version' or egress_policy<>'explicit')
     and (prev_id is not null or kind='idea_brief_version' or family_id=id)
     and case when prev_id is null then revision = (kind<>'idea')::int
              else revision > (kind<>'idea')::int end))
);
create unique index version_predecessor on nebula_graph.record_versions(owner_id,prev_id)
  where prev_id is not null;
create unique index version_root on nebula_graph.record_versions(owner_id,kind,family_id)
  where prev_id is null;
create unique index version_head on nebula_graph.record_versions(owner_id,kind,family_id)
  where is_head;

create table nebula_graph.ideas (
  owner_id text not null,
  id text not null,
  kind text generated always as ('idea'::text) stored,
  title text not null check (btrim(title)<>''),
  summary text not null default '',
  description text not null default '',
  source_text text not null default '',
  tags text[] not null default '{}',
  primary key (owner_id,id),
  foreign key (owner_id,kind,id) references record_versions(owner_id,kind,id)
);
create table nebula_graph.assets (
  owner_id text not null,
  id text not null,
  kind text not null default 'asset' check (kind in ('asset','person')),
  name text not null check (btrim(name)<>''),
  asset_kind text not null,
  home_category text check (home_category in ('strength','barrier','criterion')),
  description text not null default '',
  details jsonb not null default '{}' check (jsonb_typeof(details)='object'),
  contact jsonb check (jsonb_typeof(contact)='object'),
  private_notes text,
  legacy_revision integer check (legacy_revision in (0,1)),
  primary key (owner_id,id),
  foreign key (owner_id,kind,id) references record_versions(owner_id,kind,id),
  check (kind='person' or (contact is null and private_notes is null))
);
create table nebula_graph.reports (
  owner_id text not null,
  id text not null,
  kind text generated always as ('idea_brief_version'::text) stored,
  idea_version_id text not null,
  origin text check (origin='prior_research_import'),
  change_reason text not null check (length(btrim(change_reason)) between 1 and 500),
  markdown text check (length(markdown)<=60000 and btrim(markdown)<>''),
  research_run_ids text[] not null default '{}',
  primary key (owner_id,id),
  foreign key (owner_id,kind,id) references record_versions(owner_id,kind,id),
  foreign key (owner_id,idea_version_id) references ideas(owner_id,id),
  check (origin is null or cardinality(research_run_ids)=0)
);
create index report_idea on nebula_graph.reports(owner_id,idea_version_id);
create table nebula_graph.report_sections (
  owner_id text not null,
  report_id text not null,
  section_no integer not null check (section_no between 0 and 7),
  content text not null default '' check (length(content)<=4000),
  start_pos integer,
  end_pos integer,
  facts text[] not null default '{}',
  owner_decisions text[] not null default '{}',
  ai_inferences text[] not null default '{}',
  unconfirmed text[] not null default '{}',
  primary key (owner_id,report_id,section_no),
  foreign key (owner_id,report_id) references reports(owner_id,id),
  check ((start_pos is null)=(end_pos is null) and start_pos>=0 and end_pos>start_pos)
);

-- A deferred reverse check makes a bare ledger entry impossible, even in a batch.
create view nebula_graph.core_bodies with (security_invoker=true) as
  select owner_id,kind,id from ideas
  union all
  select a.owner_id,a.kind,a.id from assets a join record_versions v using(owner_id,id)
    where (a.legacy_revision is null or v.revision=1)
      and (v.egress_policy='local_only' or (a.details='{}' and coalesce(a.contact,'{}')='{}'
        and coalesce(a.private_notes,'')=''))
  union all
  select r.owner_id,r.kind,r.id from reports r
    join record_versions b using(owner_id,id)
    join record_versions i on i.owner_id=r.owner_id and i.id=r.idea_version_id
    where b.family_id=i.family_id
      and (select count(*) from report_sections s where s.owner_id=r.owner_id and s.report_id=r.id
           and (s.start_pos is null or s.end_pos<=length(r.markdown)))=8;
create view nebula_graph.version_bodies with (security_invoker=true) as
  select * from core_bodies;

create function nebula_graph.check_version() returns trigger
language plpgsql set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  if not exists (select from version_bodies b
                 where (b.owner_id,b.kind,b.id)=(new.owner_id,new.kind,new.id))
     or (new.prev_id is not null and not exists (
       select from record_versions p where p.owner_id=new.owner_id and p.id=new.prev_id
         and p.revision=new.revision-1))
     or exists (select from record_versions v where v.owner_id=new.owner_id and v.id=new.id
                and v.is_head=exists(select from record_versions c
                                     where c.owner_id=v.owner_id and c.prev_id=v.id))
     or exists (select from record_versions p where p.owner_id=new.owner_id
                and p.id=new.prev_id and p.is_head)
  then raise check_violation using message='invalid version chain or body'; end if;
  return null;
end $$;
create constraint trigger verify_version after insert or update on nebula_graph.record_versions
  deferrable initially deferred for each row execute function nebula_graph.check_version();

create function nebula_graph.keep_version() returns trigger
language plpgsql set search_path=pg_catalog,pg_temp as $$
begin
  if tg_table_name='record_versions' and tg_op='UPDATE' then
    if old.is_head and not new.is_head and (to_jsonb(old)-'is_head')=(to_jsonb(new)-'is_head')
    then return new; end if;
  end if;
  raise check_violation using message='versions are append only';
end $$;

-- Used only by migrations. New objects stay sealed until the read/write rollout.
create function nebula_graph.seal_version_table(target regclass) returns void
language plpgsql set search_path=pg_catalog,pg_temp as $$
begin
  execute format('alter table %s enable row level security',target);
  execute format('revoke all on %s from public,anon,authenticated,service_role,
                  nebula_graph_reader,nebula_graph_writer',target);
  execute format('create trigger append_only before update or delete on %s
                  for each row execute function nebula_graph.keep_version()',target);
end $$;
revoke all on function nebula_graph.seal_version_table(regclass),nebula_graph.check_version(),
  nebula_graph.keep_version() from public,anon,authenticated,service_role;
revoke all on nebula_graph.core_bodies,nebula_graph.version_bodies
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
select nebula_graph.seal_version_table(t::regclass)
from unnest(array['record_versions','ideas','assets','reports','report_sections']) t;
commit;
