-- Disable/delete the dedicated Edge Function and Worker first. Retains all rows.
-- No DROP OWNED/CASCADE: unexpected dependencies must abort this transaction.
begin;
drop policy mcp_probe_nodes on nebula_feasibility.nodes;
drop policy mcp_probe_versions on nebula_feasibility.versions;
drop policy mcp_probe_receipts on nebula_feasibility.receipts;
revoke execute on function nebula_feasibility.write_node(uuid,text,text,text,boolean,integer,text)
  from nebula_mcp_probe;
revoke select, insert on nebula_feasibility.nodes, nebula_feasibility.versions,
  nebula_feasibility.receipts from nebula_mcp_probe;
revoke update (current_revision, shareable) on nebula_feasibility.nodes from nebula_mcp_probe;
revoke usage on schema nebula_feasibility from nebula_mcp_probe;
revoke nebula_mcp_probe from postgres;
drop role nebula_mcp_probe;
commit;
