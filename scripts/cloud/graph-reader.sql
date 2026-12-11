-- Runtime read-only role. The browser/MCP identity is checked by the gateway;
-- the private Python Worker can read this owner's records, never other apps.
begin;
create role nebula_graph_reader nologin noinherit nobypassrls connection limit 5;
alter role nebula_graph_reader set default_transaction_read_only=on;
grant usage on schema nebula_graph to nebula_graph_reader;
grant select on nebula_graph.nodes,nebula_graph.relationships to nebula_graph_reader;
create policy graph_owner_read on nebula_graph.nodes for select to nebula_graph_reader
  using(record->'properties'->>'owner_id'='owner-mvp');
create policy graph_owner_edges on nebula_graph.relationships for select to nebula_graph_reader
  using(exists(select 1 from nebula_graph.nodes n where n.element_id=source_element_id
    and n.record->'properties'->>'owner_id'='owner-mvp')
    and exists(select 1 from nebula_graph.nodes n where n.element_id=target_element_id
    and n.record->'properties'->>'owner_id'='owner-mvp'));
commit;
