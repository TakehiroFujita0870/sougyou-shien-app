-- Additive, synthetic-only access. Existing application policies are untouched.
begin;
create role nebula_mcp_probe nologin noinherit nosuperuser nobypassrls;
grant nebula_mcp_probe to postgres with inherit false, set true;
grant usage on schema nebula_feasibility to nebula_mcp_probe;
grant select, insert on nebula_feasibility.nodes, nebula_feasibility.versions,
  nebula_feasibility.receipts to nebula_mcp_probe;
-- SELECT FOR UPDATE in the shared writer requires UPDATE privilege.
grant update (current_revision, shareable) on nebula_feasibility.nodes to nebula_mcp_probe;
grant execute on function nebula_feasibility.write_node(uuid,text,text,text,boolean,integer,text)
  to nebula_mcp_probe;
create policy mcp_probe_nodes on nebula_feasibility.nodes to nebula_mcp_probe
  using (owner_id='00000000-0000-4000-8000-000000000011'::uuid
    and id ~ '^mcp-probe-[A-Z0-9-]{6,32}$' and kind='Source' and shareable and not deleted)
  with check (owner_id='00000000-0000-4000-8000-000000000011'::uuid
    and id ~ '^mcp-probe-[A-Z0-9-]{6,32}$' and kind='Source' and shareable and not deleted);
create policy mcp_probe_versions on nebula_feasibility.versions to nebula_mcp_probe
  using (owner_id='00000000-0000-4000-8000-000000000011'::uuid
    and node_id ~ '^mcp-probe-[A-Z0-9-]{6,32}$')
  with check (owner_id='00000000-0000-4000-8000-000000000011'::uuid
    and node_id ~ '^mcp-probe-[A-Z0-9-]{6,32}$');
create policy mcp_probe_receipts on nebula_feasibility.receipts to nebula_mcp_probe
  using (owner_id='00000000-0000-4000-8000-000000000011'::uuid
    and node_id ~ '^mcp-probe-[A-Z0-9-]{6,32}$' and request_key=node_id)
  with check (owner_id='00000000-0000-4000-8000-000000000011'::uuid
    and node_id ~ '^mcp-probe-[A-Z0-9-]{6,32}$' and request_key=node_id);
commit;
