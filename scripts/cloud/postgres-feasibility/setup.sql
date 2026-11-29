-- M-0 synthetic-only spike. Apply only to the explicitly approved project.
-- Deliberately fails if the schema already exists; never overwrites another run.
begin;
create schema nebula_feasibility;
comment on schema nebula_feasibility is 'Nebula M-0 synthetic-only feasibility spike';
revoke all on schema nebula_feasibility from public, anon, authenticated;

create table nebula_feasibility.nodes (
  owner_id uuid not null,
  id text not null,
  kind text not null check (kind in ('Idea', 'Asset', 'Source')),
  current_revision integer not null check (current_revision > 0),
  shareable boolean not null default false,
  deleted boolean not null default false,
  primary key (owner_id, id)
);
create table nebula_feasibility.versions (
  owner_id uuid not null,
  node_id text not null,
  revision integer not null check (revision > 0),
  markdown text not null,
  primary key (owner_id, node_id, revision),
  foreign key (owner_id, node_id)
    references nebula_feasibility.nodes (owner_id, id)
);
alter table nebula_feasibility.nodes add constraint current_version_exists
  foreign key (owner_id, id, current_revision)
  references nebula_feasibility.versions (owner_id, node_id, revision)
  deferrable initially deferred;

create table nebula_feasibility.receipts (
  owner_id uuid not null,
  request_key text not null,
  request_hash text not null,
  node_id text not null,
  revision integer not null,
  primary key (owner_id, request_key),
  foreign key (owner_id, node_id, revision)
    references nebula_feasibility.versions (owner_id, node_id, revision)
);
create table nebula_feasibility.relations (
  owner_id uuid not null,
  id text not null,
  source_id text not null,
  target_id text not null,
  predicate text not null,
  basis_node_id text not null,
  basis_revision integer not null,
  quote text not null check (length(quote) > 0),
  active boolean not null default true,
  shareable boolean not null default false,
  expires_at timestamptz,
  primary key (owner_id, id),
  unique (owner_id, source_id, target_id, predicate, basis_node_id, basis_revision),
  foreign key (owner_id, source_id) references nebula_feasibility.nodes (owner_id, id),
  foreign key (owner_id, target_id) references nebula_feasibility.nodes (owner_id, id),
  foreign key (owner_id, basis_node_id, basis_revision)
    references nebula_feasibility.versions (owner_id, node_id, revision)
);

-- No Data API grants, no exposed schema, and no permissive RLS policies.
alter table nebula_feasibility.nodes enable row level security;
alter table nebula_feasibility.versions enable row level security;
alter table nebula_feasibility.receipts enable row level security;
alter table nebula_feasibility.relations enable row level security;
revoke all on all tables in schema nebula_feasibility from public, anon, authenticated;

create function nebula_feasibility.write_node(
  p_owner uuid, p_id text, p_kind text, p_markdown text,
  p_shareable boolean, p_expected integer, p_key text
) returns integer
language plpgsql security invoker set search_path = '' as $$
declare
  saved nebula_feasibility.receipts%rowtype;
  current_node nebula_feasibility.nodes%rowtype;
  fingerprint text;
  next_revision integer;
begin
  if p_owner is null or p_id is null or length(p_id) = 0
     or p_key is null or length(p_key) = 0 or p_expected is null
     or p_expected < 0 or p_markdown is null or p_shareable is null
     or p_kind is null or p_kind not in ('Idea', 'Asset', 'Source') then
    raise exception 'invalid synthetic write' using errcode = '22023';
  end if;
  -- Owner-scoped serialization covers both initial writes and request retries.
  perform pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(p_owner::text, 0));
  fingerprint := pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
    pg_catalog.jsonb_build_array(p_id, p_kind, p_markdown, p_shareable, p_expected)::text,
    'UTF8')), 'hex');
  select * into saved from nebula_feasibility.receipts
    where owner_id = p_owner and request_key = p_key;
  if found then
    if saved.request_hash <> fingerprint then
      raise exception 'request key reused with different input' using errcode = '22023';
    end if;
    return saved.revision;
  end if;
  select * into current_node from nebula_feasibility.nodes
    where owner_id = p_owner and id = p_id for update;
  if found then
    if current_node.current_revision <> p_expected or current_node.deleted
       or current_node.kind <> p_kind then
      raise exception 'revision conflict' using errcode = '40001';
    end if;
    next_revision := p_expected + 1;
    update nebula_feasibility.nodes set current_revision = next_revision,
      shareable = p_shareable where owner_id = p_owner and id = p_id;
  else
    if p_expected <> 0 then
      raise exception 'revision conflict' using errcode = '40001';
    end if;
    next_revision := 1;
    insert into nebula_feasibility.nodes values
      (p_owner, p_id, p_kind, next_revision, p_shareable, false);
  end if;
  insert into nebula_feasibility.versions values (p_owner, p_id, next_revision, p_markdown);
  insert into nebula_feasibility.receipts values
    (p_owner, p_key, fingerprint, p_id, next_revision);
  return next_revision;
end;
$$;
revoke all on function nebula_feasibility.write_node(uuid,text,text,text,boolean,integer,text)
  from public, anon, authenticated;

-- Owner/share/current filtering also covers the evidence node and its revision.
-- This is only a retrieval projection; semantic candidate evaluation remains
-- the existing product processor's responsibility, not a new SQL classifier.
create view nebula_feasibility.visible_relations with (security_invoker = true) as
select r.* from nebula_feasibility.relations r
join nebula_feasibility.nodes s on (s.owner_id, s.id) = (r.owner_id, r.source_id)
join nebula_feasibility.nodes t on (t.owner_id, t.id) = (r.owner_id, r.target_id)
join nebula_feasibility.nodes b on (b.owner_id, b.id) = (r.owner_id, r.basis_node_id)
join nebula_feasibility.versions v
  on (v.owner_id, v.node_id, v.revision) = (r.owner_id, r.basis_node_id, r.basis_revision)
where r.active and r.shareable and (r.expires_at is null or r.expires_at > now())
  and s.shareable and not s.deleted and t.shareable and not t.deleted
  and b.shareable and not b.deleted and b.current_revision = r.basis_revision
  and position(r.quote in v.markdown) > 0;
revoke all on nebula_feasibility.visible_relations from public, anon, authenticated;
commit;
