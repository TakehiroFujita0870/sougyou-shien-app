-- Append-only revisions for aggregate records whose logical node identity is stable.
-- Apply after graph-store.sql, graph-reader.sql, and graph-runtime.sql.
begin;

create table nebula_graph.aggregate_snapshots (
  element_id text not null check (length(element_id) between 1 and 512),
  snapshot_sequence bigint not null check (snapshot_sequence > 0),
  record jsonb not null,
  created_at timestamptz not null default now(),
  primary key (element_id, snapshot_sequence),
  check ((record->>'element_id'=element_id) is true),
  check ((record->>'record_type'='node') is true),
  check ((jsonb_typeof(record->'properties')='object') is true),
  check ((jsonb_typeof(record->'labels')='array') is true),
  check (nullif(record->'properties'->>'owner_id','') is not null),
  check (nullif(record->'properties'->>'id','') is not null)
);
alter table nebula_graph.aggregate_snapshots enable row level security;

-- Policies use base_nodes, never read_nodes, to avoid RLS recursion.
create or replace view nebula_graph.base_nodes with (security_invoker=true) as
  select element_id,record from nebula_graph.nodes
  union all
  select element_id,record from nebula_graph.runtime_nodes;

create policy graph_aggregate_snapshots_read on nebula_graph.aggregate_snapshots for select
  to nebula_graph_reader,nebula_graph_writer
  using(record->'properties'->>'owner_id'='owner-mvp');
create policy graph_aggregate_snapshots_insert on nebula_graph.aggregate_snapshots for insert
  to nebula_graph_writer with check(
    nebula_graph.aggregate_snapshots.record->'properties'->>'owner_id'='owner-mvp'
    and exists(select 1 from nebula_graph.base_nodes b
      where b.element_id=nebula_graph.aggregate_snapshots.element_id
        and b.record->'properties'->>'owner_id'='owner-mvp'
        and b.record->'properties'->>'id'=
          nebula_graph.aggregate_snapshots.record->'properties'->>'id'
        and b.record->'properties'->>'node_type' is not distinct from
          nebula_graph.aggregate_snapshots.record->'properties'->>'node_type'
        and b.record->'labels'=nebula_graph.aggregate_snapshots.record->'labels'
        and (b.record->'properties'->>'node_type' in ('source','research_campaign')
          or (b.record->'labels') ? 'FounderGraphJob')));

-- Snapshot order is independent of domain revision/version. The follow-up
-- graph-runtime-integrity migration enforces next-sequence under the same
-- owner advisory lock used by the writer.
create or replace view nebula_graph.read_nodes with (security_invoker=true) as
  select b.element_id,coalesce(latest.record,b.record) record
  from nebula_graph.base_nodes b
  left join lateral (
    select s.record from nebula_graph.aggregate_snapshots s
    where s.element_id=b.element_id
    order by s.snapshot_sequence desc limit 1
  ) latest on true;

revoke all on table nebula_graph.aggregate_snapshots
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
revoke all on nebula_graph.base_nodes,nebula_graph.read_nodes
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
grant select on table nebula_graph.aggregate_snapshots to nebula_graph_reader,nebula_graph_writer;
grant insert on table nebula_graph.aggregate_snapshots to nebula_graph_writer;
grant select on nebula_graph.base_nodes,nebula_graph.read_nodes
  to nebula_graph_reader,nebula_graph_writer;

commit;
