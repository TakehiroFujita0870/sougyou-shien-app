-- Round-trip the original contract from typed fields. Every shape is scoped to the owner.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;
create table operation_shapes (
  owner_id text not null, id text not null, kind text not null,
  element_id text not null, labels text[] not null,
  primary key(owner_id,id), unique(owner_id,element_id),
  foreign key(owner_id,id,kind) references operation_property_keys(owner_id,id,kind)
);
select seal_version_table('nebula_graph.operation_shapes');

create view version_payloads with (security_invoker=true) as
  select v.owner_id,v.id,v.kind,s.element_id,s.labels,s.outer_keys,s.outer_revision,
    s.null_node_type,s.command_fingerprint,s.search_text,
    operation_pick(jsonb_build_object(
      'id',v.id,'owner_id',v.owner_id,'status',v.status,'egress_policy',v.egress_policy,
      'revision',v.revision,'supersedes_id',v.prev_id,'provenance',v.provenance,
      'created_at',s.created_text,'updated_at',s.updated_text) || b.body,s.payload_keys) v
  from record_versions v join record_shapes s using(owner_id,id,kind)
  join (
    select * from core_payloads union all select * from source_payloads
    union all select * from relation_payloads union all select * from operation_payloads
  ) b using(owner_id,id,kind);

create view typed_properties with (security_invoker=true) as
  select owner_id,id,kind,element_id,labels,operation_pick(v || jsonb_build_object(
    'node_type',case when not null_node_type then kind end,'revision',outer_revision,
    'command_fingerprint',command_fingerprint,'search_text',search_text),outer_keys) p,v
  from version_payloads
  union all
  select s.owner_id,s.id,s.kind,s.element_id,s.labels,q.p,(q.p->>'payload_json')::jsonb v
  from operation_shapes s join operation_properties q using(owner_id,id,kind);

create view typed_nodes with (security_invoker=true) as
  select owner_id,id,kind,element_id,jsonb_build_object(
    'record_type','node','element_id',element_id,'labels',labels,
    'properties',case when kind like 'FounderGraph%' then p
                      else p||jsonb_build_object('payload_json',v::text) end) record
  from typed_properties;

create view typed_relationships with (security_invoker=true) as
  select l.owner_id,l.element_id,a.element_id source_element_id,b.element_id target_element_id,
    jsonb_build_object('record_type','relationship','element_id',l.element_id,
      'start_node_element_id',a.element_id,'end_node_element_id',b.element_id,
      'type',l.kind,'properties',l.p) record
  from link_projection l join record_shapes a on (a.owner_id,a.id)=(l.owner_id,l.from_id)
  join record_shapes b on (b.owner_id,b.id)=(l.owner_id,l.to_id);

create function load_entities(batch jsonb) returns void
language plpgsql set search_path=pg_catalog,nebula_graph,pg_temp as $$
begin
  perform load_ledger(batch);
  perform load_sources(batch);
  perform load_core(batch);
  perform load_relations(batch);
  perform load_operations(batch);
  insert into operation_shapes(owner_id,id,kind,element_id,labels)
    select owner_id,id,kind,element_id,labels from jsonb_to_recordset(batch)
      n(owner_id text,id text,kind text,element_id text,labels text[])
    where kind like 'FounderGraph%';
end $$;

create function prepare_links(records jsonb) returns jsonb
language plpgsql set search_path=pg_catalog,nebula_graph,pg_temp as $$
declare batch jsonb;
begin
  select coalesce(jsonb_agg(jsonb_build_object(
    'owner_id',a.owner_id,'element_id',r->>'element_id','id',r->'properties'->>'id',
    'kind',r->>'type','from_id',a.id,'to_id',b.id,'p',r->'properties')),'[]'::jsonb)
  into batch from jsonb_array_elements(records) r
    join record_shapes a on a.element_id=r->>'start_node_element_id' and a.owner_id='owner-mvp'
    join record_shapes b on b.element_id=r->>'end_node_element_id' and b.owner_id=a.owner_id
  where r->>'record_type'='relationship' and r->>'element_id'<>'';
  if records is null or jsonb_array_length(batch)<>jsonb_array_length(records)
    then raise check_violation using message='unresolved relationship endpoint'; end if;
  return batch;
end $$;

revoke all on version_payloads,typed_properties,typed_nodes,typed_relationships
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
revoke all on function load_entities(jsonb),prepare_links(jsonb)
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
commit;
