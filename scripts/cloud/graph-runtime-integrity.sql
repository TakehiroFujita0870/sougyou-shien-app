-- Strengthen runtime identity checks and serialize aggregate snapshot order.
-- Apply after graph-runtime.sql and graph-aggregate.sql.
begin;

do $migration$
begin
  if not exists(select 1 from pg_catalog.pg_constraint
      where conrelid='nebula_graph.nodes'::regclass
        and conname='graph_nodes_no_runtime_element_ids') then
    alter table nebula_graph.nodes add constraint graph_nodes_no_runtime_element_ids
      check(element_id not like 'runtime-%');
  end if;
  if not exists(select 1 from pg_catalog.pg_constraint
      where conrelid='nebula_graph.relationships'::regclass
        and conname='graph_relationships_no_runtime_element_ids') then
    alter table nebula_graph.relationships add constraint graph_relationships_no_runtime_element_ids
      check(element_id not like 'runtime-%');
  end if;
  if not exists(select 1 from pg_catalog.pg_constraint
      where conrelid='nebula_graph.runtime_nodes'::regclass
        and conname='graph_runtime_nodes_element_id_format') then
    alter table nebula_graph.runtime_nodes add constraint graph_runtime_nodes_element_id_format
      check(element_id ~ '^runtime-node:[0-9a-f]{64}$' and char_length(element_id)=77);
  end if;
  if not exists(select 1 from pg_catalog.pg_constraint
      where conrelid='nebula_graph.runtime_relationships'::regclass
        and conname='graph_runtime_relationships_element_id_format') then
    alter table nebula_graph.runtime_relationships add constraint graph_runtime_relationships_element_id_format
      check(element_id ~ '^runtime-relationship:[0-9a-f]{64}$' and char_length(element_id)=85);
  end if;
end;
$migration$;

alter policy graph_runtime_nodes_insert on nebula_graph.runtime_nodes
  with check(
    nebula_graph.runtime_nodes.record->'properties'->>'owner_id'='owner-mvp'
    and not exists(select 1 from nebula_graph.nodes raw_node
      where raw_node.element_id=nebula_graph.runtime_nodes.element_id)
    and not exists(select 1 from nebula_graph.nodes raw_node
      where raw_node.record->'properties'->>'owner_id'=
          nebula_graph.runtime_nodes.record->'properties'->>'owner_id'
        and raw_node.record->'properties'->>'id'=
          nebula_graph.runtime_nodes.record->'properties'->>'id'));

alter policy graph_runtime_relationships_insert on nebula_graph.runtime_relationships
  with check(
    nebula_graph.runtime_relationships.record->'properties'->>'owner_id'='owner-mvp'
    and exists(select 1 from nebula_graph.read_nodes n
      where n.element_id=nebula_graph.runtime_relationships.record->>'start_node_element_id'
        and n.record->'properties'->>'owner_id'='owner-mvp')
    and exists(select 1 from nebula_graph.read_nodes n
      where n.element_id=nebula_graph.runtime_relationships.record->>'end_node_element_id'
        and n.record->'properties'->>'owner_id'='owner-mvp')
    and not exists(select 1 from nebula_graph.relationships raw_edge
      where raw_edge.element_id=nebula_graph.runtime_relationships.element_id)
    and not exists(select 1 from nebula_graph.relationships raw_edge
      where raw_edge.record->'properties'->>'owner_id'=
          nebula_graph.runtime_relationships.record->'properties'->>'owner_id'
        and raw_edge.record->'properties'->>'id'=
          nebula_graph.runtime_relationships.record->'properties'->>'id'));

create or replace function nebula_graph.enforce_aggregate_snapshot_sequence()
returns trigger
language plpgsql
security invoker
set search_path=pg_catalog
as $function$
declare
  snapshot_owner text := new.record->'properties'->>'owner_id';
  expected_sequence bigint;
begin
  if snapshot_owner is null or snapshot_owner = '' then
    raise exception 'aggregate snapshot owner is invalid' using errcode='23514';
  end if;

  -- The current database contract exposes only the fixed owner to writers;
  -- using that lock key also prevents untrusted row data selecting a lock.
  perform pg_catalog.pg_advisory_xact_lock(
    pg_catalog.hashtextextended('nebula-write:owner-mvp', 0));

  select coalesce(max(s.snapshot_sequence), 0) + 1
    into expected_sequence
    from nebula_graph.aggregate_snapshots s
    where s.element_id = new.element_id;

  if new.snapshot_sequence is distinct from expected_sequence then
    raise exception 'aggregate snapshot sequence is not next' using errcode='23514';
  end if;
  return new;
end;
$function$;

drop trigger if exists graph_aggregate_snapshot_sequence on nebula_graph.aggregate_snapshots;
create trigger graph_aggregate_snapshot_sequence
  before insert on nebula_graph.aggregate_snapshots
  for each row execute function nebula_graph.enforce_aggregate_snapshot_sequence();

revoke all on function nebula_graph.enforce_aggregate_snapshot_sequence()
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
grant execute on function nebula_graph.enforce_aggregate_snapshot_sequence()
  to nebula_graph_writer;

commit;
