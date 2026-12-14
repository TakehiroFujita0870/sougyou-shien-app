-- Reusable owner-only public projection. Source graph mutations invalidate it
-- in the same transaction via graph-search-source-generation.sql.
begin;

create table if not exists nebula_graph.audit_projection (
  owner_id text primary key check (owner_id = 'owner-mvp'),
  generation bigint not null check (generation >= 0),
  projection_version integer not null,
  valid_until timestamptz,
  projection jsonb not null check (projection->>'scope' = 'current_shareable_graph')
);
alter table nebula_graph.audit_projection enable row level security;
revoke all on nebula_graph.audit_projection from public, anon, authenticated, service_role,
  nebula_graph_reader, nebula_graph_writer;
grant select on nebula_graph.audit_projection to nebula_graph_reader, nebula_graph_writer;
grant insert, update on nebula_graph.audit_projection to nebula_graph_writer;
drop policy if exists owner_audit_read on nebula_graph.audit_projection;
create policy owner_audit_read on nebula_graph.audit_projection for select
  to nebula_graph_reader, nebula_graph_writer using (owner_id = 'owner-mvp');
drop policy if exists owner_audit_insert on nebula_graph.audit_projection;
create policy owner_audit_insert on nebula_graph.audit_projection for insert
  to nebula_graph_writer with check (owner_id = 'owner-mvp');
drop policy if exists owner_audit_update on nebula_graph.audit_projection;
create policy owner_audit_update on nebula_graph.audit_projection for update
  to nebula_graph_writer using (owner_id = 'owner-mvp') with check (owner_id = 'owner-mvp');
drop policy if exists graph_generation_reader on nebula_graph.search_source_generation;
create policy graph_generation_reader on nebula_graph.search_source_generation for select
  to nebula_graph_reader using (owner_id = 'owner-mvp');
grant select on nebula_graph.search_source_generation to nebula_graph_reader;

commit;
