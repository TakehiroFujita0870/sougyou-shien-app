-- M-1a: exact physical record intake, private and independent of public/Auth.
begin;
create schema nebula_graph;
revoke all on schema nebula_graph from public, anon, authenticated, service_role;
create role nebula_graph_importer nologin noinherit nobypassrls;
grant nebula_graph_importer to postgres with inherit false, set true;
grant usage on schema nebula_graph to nebula_graph_importer;

create table nebula_graph.import_chunks (
  id text primary key check (id ~ '^(nodes|relationships|indexes|constraints)-[0-9]+$'),
  kind text not null check (kind in ('nodes','relationships','indexes','constraints')),
  content_hash text not null check (content_hash ~ '^[a-f0-9]{64}$'),
  bytes integer not null check (bytes between 1 and 500000),
  records integer not null check (records between 1 and 2000),
  applied boolean not null default false
);
create table nebula_graph.nodes (
  element_id text primary key,
  import_chunk_id text not null references nebula_graph.import_chunks(id),
  raw_line text not null,
  record jsonb generated always as (raw_line::jsonb) stored,
  check ((raw_line::jsonb->>'element_id'=element_id) is true),
  check ((raw_line::jsonb->>'record_type'='node') is true),
  check ((jsonb_typeof(raw_line::jsonb->'properties')='object') is true),
  check ((jsonb_typeof(raw_line::jsonb->'labels')='array') is true)
);
create index graph_nodes_owner_id on nebula_graph.nodes
  ((record->'properties'->>'owner_id'),(record->'properties'->>'id'));
create index graph_nodes_type on nebula_graph.nodes
  ((record->'properties'->>'owner_id'),(record->'properties'->>'node_type'));
create table nebula_graph.relationships (
  element_id text primary key,
  import_chunk_id text not null references nebula_graph.import_chunks(id),
  source_element_id text not null references nebula_graph.nodes(element_id),
  target_element_id text not null references nebula_graph.nodes(element_id),
  raw_line text not null,
  record jsonb generated always as (raw_line::jsonb) stored,
  check ((raw_line::jsonb->>'element_id'=element_id) is true),
  check ((raw_line::jsonb->>'record_type'='relationship') is true),
  check ((raw_line::jsonb->>'start_node_element_id'=source_element_id) is true),
  check ((raw_line::jsonb->>'end_node_element_id'=target_element_id) is true),
  check ((jsonb_typeof(raw_line::jsonb->'properties')='object') is true)
);
create index graph_edges_source on nebula_graph.relationships(source_element_id);
create index graph_edges_target on nebula_graph.relationships(target_element_id);
create table nebula_graph.schema_definitions (
  kind text not null check (kind in ('indexes','constraints')),
  name text not null,
  import_chunk_id text not null references nebula_graph.import_chunks(id),
  raw_line text not null,
  primary key(kind,name),
  check (raw_line::jsonb->>'name'=name)
);
alter table nebula_graph.nodes enable row level security;
alter table nebula_graph.relationships enable row level security;
alter table nebula_graph.schema_definitions enable row level security;
alter table nebula_graph.import_chunks enable row level security;
revoke all on all tables in schema nebula_graph from public, anon, authenticated, service_role;
grant select,insert on nebula_graph.nodes,nebula_graph.relationships,nebula_graph.schema_definitions to nebula_graph_importer;
grant select on nebula_graph.import_chunks to nebula_graph_importer;
grant update(applied) on nebula_graph.import_chunks to nebula_graph_importer;
create policy graph_import_nodes on nebula_graph.nodes to nebula_graph_importer using(true) with check(true);
create policy graph_import_edges on nebula_graph.relationships to nebula_graph_importer using(true) with check(true);
create policy graph_import_schema on nebula_graph.schema_definitions to nebula_graph_importer using(true) with check(true);
create policy graph_import_chunks on nebula_graph.import_chunks to nebula_graph_importer using(true) with check(true);

create function nebula_graph.import_chunk(p_id text,p_text text) returns jsonb
language plpgsql security invoker set search_path='' as $$
declare slot nebula_graph.import_chunks%rowtype; line text; document jsonb; seen integer:=0; prior text; prior_chunk text; inserted integer;
begin
  select * into slot from nebula_graph.import_chunks where id=p_id for update;
  if not found or p_text is null or octet_length(p_text)<>slot.bytes
    or encode(sha256(convert_to(p_text,'UTF8')),'hex')<>slot.content_hash
    or right(p_text,1)<>chr(10) then raise exception 'invalid import chunk' using errcode='22023'; end if;
  if slot.applied then return jsonb_build_object('records',slot.records,'replayed',true); end if;
  foreach line in array string_to_array(left(p_text,length(p_text)-1),chr(10)) loop
    document:=line::jsonb; seen:=seen+1;
    if slot.kind='nodes' then
      insert into nebula_graph.nodes(element_id,import_chunk_id,raw_line) values(document->>'element_id',p_id,line) on conflict do nothing;
      get diagnostics inserted=row_count;
      select raw_line,import_chunk_id into prior,prior_chunk from nebula_graph.nodes where element_id=document->>'element_id';
    elsif slot.kind='relationships' then
      insert into nebula_graph.relationships(element_id,import_chunk_id,source_element_id,target_element_id,raw_line)
        values(document->>'element_id',p_id,document->>'start_node_element_id',document->>'end_node_element_id',line) on conflict do nothing;
      get diagnostics inserted=row_count;
      select raw_line,import_chunk_id into prior,prior_chunk from nebula_graph.relationships where element_id=document->>'element_id';
    else
      insert into nebula_graph.schema_definitions(kind,name,import_chunk_id,raw_line) values(slot.kind,document->>'name',p_id,line) on conflict do nothing;
      get diagnostics inserted=row_count;
      select raw_line,import_chunk_id into prior,prior_chunk from nebula_graph.schema_definitions where kind=slot.kind and name=document->>'name';
    end if;
    if inserted<>1 or prior is distinct from line or prior_chunk is distinct from p_id then raise exception 'import conflict' using errcode='23505'; end if;
  end loop;
  if seen<>slot.records then raise exception 'import count mismatch' using errcode='22023'; end if;
  update nebula_graph.import_chunks set applied=true where id=p_id;
  return jsonb_build_object('records',seen,'replayed',false);
exception when others then
  raise exception 'graph import rejected' using errcode='22023',detail='';
end;
$$;
revoke all on function nebula_graph.import_chunk(text,text) from public,anon,authenticated,service_role;
grant execute on function nebula_graph.import_chunk(text,text) to nebula_graph_importer;
commit;
