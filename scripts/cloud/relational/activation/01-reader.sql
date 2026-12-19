-- Apply only to a verified shadow or during the explicit switch.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;
do $$
declare t text;
begin
  foreach t in array array[
    'record_versions','record_shapes','ideas','assets','reports','report_sections',
    'core_section_shapes','core_body_nulls','sources','source_versions','passages',
    'claims','evidence','facets','section_claims','section_evidence','source_load_shapes',
    'relations','relation_evidence','campaigns','campaign_states','research_runs','run_evidence',
    'decisions','decision_refs','graph_jobs','events','operation_property_keys','operation_shapes','link_witnesses','cleanup_receipts'
  ] loop
    execute format('create policy private_read on nebula_graph.%I for select
      to nebula_graph_reader,nebula_graph_writer using(owner_id=''owner-mvp'')',t);
    execute format('grant select on nebula_graph.%I to nebula_graph_reader,nebula_graph_writer',t);
  end loop;
end $$;
grant execute on function operation_pick(jsonb,text[]) to nebula_graph_reader,nebula_graph_writer;
grant select on core_raw_payloads,core_payloads,source_payloads,relation_payloads,
  operation_payloads,operation_properties,version_payloads,typed_properties,
  typed_nodes,typed_link_targets,link_projection,typed_relationships
  to nebula_graph_reader,nebula_graph_writer;
commit;
