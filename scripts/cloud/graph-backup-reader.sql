-- Read-only backup access inside the existing private owner boundary.
begin;

grant select on nebula_graph.import_chunks,nebula_graph.schema_definitions,
  nebula_graph.runtime_receipts to nebula_graph_reader;

-- Schema definitions are application-wide technical metadata, not user payloads.
create policy graph_owner_backup_schema on nebula_graph.schema_definitions
  for select to nebula_graph_reader using(true);
create policy graph_owner_backup_chunks on nebula_graph.import_chunks
  for select to nebula_graph_reader using(
    exists(select 1 from nebula_graph.nodes n
      where n.import_chunk_id=nebula_graph.import_chunks.id)
    or exists(select 1 from nebula_graph.relationships r
      where r.import_chunk_id=nebula_graph.import_chunks.id)
    or exists(select 1 from nebula_graph.schema_definitions s
      where s.import_chunk_id=nebula_graph.import_chunks.id));
create policy graph_owner_backup_receipts on nebula_graph.runtime_receipts
  for select to nebula_graph_reader using(owner_id='owner-mvp');

commit;
