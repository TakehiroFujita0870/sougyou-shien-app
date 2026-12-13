-- Monotonic source-write generation used to fence index work after inference.
-- Apply after graph-search-index-queue.sql and before deploying generation-aware workers.
-- This migration is safe to rerun: the singleton row and functions are idempotent,
-- and each statement-level trigger is dropped before being recreated.
begin;

create table if not exists nebula_graph.search_source_generation (
  owner_id text primary key check (owner_id = 'owner-mvp'),
  generation bigint not null default 0 check (generation >= 0)
);
insert into nebula_graph.search_source_generation(owner_id,generation)
values ('owner-mvp',0)
on conflict (owner_id) do nothing;

alter table nebula_graph.search_source_generation enable row level security;
drop policy if exists graph_search_source_generation_writer on nebula_graph.search_source_generation;
create policy graph_search_source_generation_writer on nebula_graph.search_source_generation
  for select to nebula_graph_writer using (owner_id='owner-mvp');
revoke all on table nebula_graph.search_source_generation
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
grant select on table nebula_graph.search_source_generation to nebula_graph_writer;

create or replace function nebula_graph.lock_search_source_generation(p_owner text)
returns bigint
language plpgsql security definer set search_path = '' as $function$
declare current_generation bigint;
begin
  if p_owner is distinct from 'owner-mvp' then
    return null;
  end if;
  select generation into current_generation
  from nebula_graph.search_source_generation
  where owner_id=p_owner
  for update;
  return current_generation;
end;
$function$;

create or replace function nebula_graph.bump_search_source_generation()
returns trigger
language plpgsql security definer set search_path = '' as $function$
begin
  update nebula_graph.search_source_generation
  set generation=generation+1
  where owner_id='owner-mvp';
  if not found then
    raise exception 'search source generation row is missing';
  end if;
  return null;
end;
$function$;

revoke all on function nebula_graph.lock_search_source_generation(text)
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
revoke all on function nebula_graph.bump_search_source_generation()
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer,nebula_graph_importer;
grant execute on function nebula_graph.lock_search_source_generation(text) to nebula_graph_writer;

do $triggers$
declare source_table text;
begin
  foreach source_table in array array[
    'nodes', 'relationships', 'runtime_nodes', 'runtime_relationships', 'aggregate_snapshots'
  ] loop
    execute format('drop trigger if exists graph_search_generation on nebula_graph.%I', source_table);
    execute format(
      'create trigger graph_search_generation after insert or update or delete or truncate on nebula_graph.%I for each statement execute function nebula_graph.bump_search_source_generation()',
      source_table
    );
  end loop;
end;
$triggers$;

comment on table nebula_graph.search_source_generation is
  'Transactional owner-wide mutation fence for AI-derived search-index work; contains no graph text.';

commit;
