-- Runtime append area. Apply after graph-store.sql and graph-reader.sql.
-- The writer transaction takes its advisory lock, checks the receipt and
-- expected revision, validates relationship endpoints through read_nodes,
-- then inserts the receipt and new records before one commit.
begin;

create role nebula_graph_writer nologin noinherit nobypassrls connection limit 5;
grant nebula_graph_writer to postgres with inherit false, set true;
grant usage on schema nebula_graph to nebula_graph_writer, nebula_graph_reader;

create table nebula_graph.runtime_nodes (
  element_id text primary key check (length(element_id) between 1 and 512),
  record jsonb not null,
  created_at timestamptz not null default now(),
  check ((record->>'element_id'=element_id) is true),
  check ((record->>'record_type'='node') is true),
  check ((jsonb_typeof(record->'properties')='object') is true),
  check ((jsonb_typeof(record->'labels')='array') is true),
  check (nullif(record->'properties'->>'owner_id','') is not null),
  check (nullif(record->'properties'->>'id','') is not null)
);
create unique index runtime_nodes_owner_id_unique
  on nebula_graph.runtime_nodes ((record->'properties'->>'owner_id'),(record->'properties'->>'id'));

create table nebula_graph.runtime_relationships (
  element_id text primary key check (length(element_id) between 1 and 512),
  record jsonb not null,
  created_at timestamptz not null default now(),
  check ((record->>'element_id'=element_id) is true),
  check ((record->>'record_type'='relationship') is true),
  check (nullif(record->>'type','') is not null),
  check (nullif(record->>'start_node_element_id','') is not null),
  check (nullif(record->>'end_node_element_id','') is not null),
  check ((jsonb_typeof(record->'properties')='object') is true),
  check (nullif(record->'properties'->>'owner_id','') is not null),
  check (nullif(record->'properties'->>'id','') is not null)
);
create unique index runtime_relationships_owner_id_unique
  on nebula_graph.runtime_relationships ((record->'properties'->>'owner_id'),(record->'properties'->>'id'));
create index runtime_relationships_source on nebula_graph.runtime_relationships
  ((record->>'start_node_element_id'));
create index runtime_relationships_target on nebula_graph.runtime_relationships
  ((record->>'end_node_element_id'));

create table nebula_graph.runtime_receipts (
  owner_id text not null check (length(owner_id) between 1 and 128),
  idempotency_key text not null check (length(idempotency_key) between 1 and 256),
  operation text not null check (length(operation) between 1 and 128),
  fingerprint text not null check (fingerprint ~ '^[a-f0-9]{64}$'),
  receipt jsonb not null check (jsonb_typeof(receipt)='object'),
  created_at timestamptz not null default now(),
  primary key(owner_id,idempotency_key)
);

create view nebula_graph.read_nodes with (security_invoker=true) as
  select element_id,record from nebula_graph.nodes
  union all
  select element_id,record from nebula_graph.runtime_nodes;

create view nebula_graph.read_relationships with (security_invoker=true) as
  select element_id,source_element_id,target_element_id,record from nebula_graph.relationships
  union all
  select element_id,record->>'start_node_element_id',record->>'end_node_element_id',record
  from nebula_graph.runtime_relationships;

alter table nebula_graph.runtime_nodes enable row level security;
alter table nebula_graph.runtime_relationships enable row level security;
alter table nebula_graph.runtime_receipts enable row level security;

create policy graph_writer_source_nodes on nebula_graph.nodes for select to nebula_graph_writer
  using(record->'properties'->>'owner_id'='owner-mvp');
create policy graph_writer_source_edges on nebula_graph.relationships for select to nebula_graph_writer
  using(exists(select 1 from nebula_graph.nodes n where n.element_id=source_element_id
    and n.record->'properties'->>'owner_id'='owner-mvp')
    and exists(select 1 from nebula_graph.nodes n where n.element_id=target_element_id
    and n.record->'properties'->>'owner_id'='owner-mvp'));

create policy graph_runtime_nodes_read on nebula_graph.runtime_nodes for select
  to nebula_graph_reader,nebula_graph_writer
  using(record->'properties'->>'owner_id'='owner-mvp');
create policy graph_runtime_nodes_insert on nebula_graph.runtime_nodes for insert to nebula_graph_writer
  with check(record->'properties'->>'owner_id'='owner-mvp');

create policy graph_runtime_relationships_read on nebula_graph.runtime_relationships for select
  to nebula_graph_reader,nebula_graph_writer using(
    nebula_graph.runtime_relationships.record->'properties'->>'owner_id'='owner-mvp'
    and exists(select 1 from nebula_graph.read_nodes n
      where n.element_id=nebula_graph.runtime_relationships.record->>'start_node_element_id'
        and n.record->'properties'->>'owner_id'='owner-mvp')
    and exists(select 1 from nebula_graph.read_nodes n
      where n.element_id=nebula_graph.runtime_relationships.record->>'end_node_element_id'
        and n.record->'properties'->>'owner_id'='owner-mvp'));
create policy graph_runtime_relationships_insert on nebula_graph.runtime_relationships for insert
  to nebula_graph_writer with check(
    nebula_graph.runtime_relationships.record->'properties'->>'owner_id'='owner-mvp'
    and exists(select 1 from nebula_graph.read_nodes n
      where n.element_id=nebula_graph.runtime_relationships.record->>'start_node_element_id'
        and n.record->'properties'->>'owner_id'='owner-mvp')
    and exists(select 1 from nebula_graph.read_nodes n
      where n.element_id=nebula_graph.runtime_relationships.record->>'end_node_element_id'
        and n.record->'properties'->>'owner_id'='owner-mvp'));

create policy graph_runtime_receipts_read on nebula_graph.runtime_receipts for select to nebula_graph_writer
  using(owner_id='owner-mvp');
create policy graph_runtime_receipts_insert on nebula_graph.runtime_receipts for insert to nebula_graph_writer
  with check(owner_id='owner-mvp');

revoke all on schema nebula_graph from public,anon,authenticated,service_role;
revoke all on table nebula_graph.nodes,nebula_graph.relationships,nebula_graph.import_chunks,
  nebula_graph.schema_definitions from public,anon,authenticated,service_role,nebula_graph_writer;
revoke all on table nebula_graph.runtime_nodes,nebula_graph.runtime_relationships,
  nebula_graph.runtime_receipts from public,anon,authenticated,service_role,
  nebula_graph_reader,nebula_graph_writer;
revoke all on nebula_graph.read_nodes,nebula_graph.read_relationships
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;

grant usage on schema nebula_graph to nebula_graph_reader,nebula_graph_writer;
grant select on nebula_graph.nodes,nebula_graph.relationships to nebula_graph_reader,nebula_graph_writer;
grant select on nebula_graph.runtime_nodes,nebula_graph.runtime_relationships
  to nebula_graph_reader,nebula_graph_writer;
grant insert on nebula_graph.runtime_nodes,nebula_graph.runtime_relationships to nebula_graph_writer;
grant select,insert on nebula_graph.runtime_receipts to nebula_graph_writer;
grant select on nebula_graph.read_nodes,nebula_graph.read_relationships
  to nebula_graph_reader,nebula_graph_writer;

commit;
