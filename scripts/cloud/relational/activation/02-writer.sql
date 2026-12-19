-- Only an explicit rollout enables the three checked commands.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;
grant insert on input_nodes,input_edges,input_states to nebula_graph_writer;
-- Deferred integrity checks run with the caller's permissions at commit.
grant select on version_bodies,core_bodies,source_bodies,relation_bodies,operation_bodies,
  current_campaign_states,input_states to nebula_graph_writer;
grant execute on function source_state_search(jsonb) to nebula_graph_writer;
commit;
