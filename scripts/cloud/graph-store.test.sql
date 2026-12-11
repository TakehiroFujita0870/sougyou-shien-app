-- Synthetic only. Run in an isolated PostgreSQL after graph-store.sql.
begin;
create table public.unrelated_migration_guard(id integer primary key);
create function pg_temp.expect(ok boolean) returns void language plpgsql as $$
begin if ok is distinct from true then raise exception 'contract assertion failed'; end if; end $$;
create function pg_temp.slot(id text,kind text,body text,n integer) returns void language sql as $$
  insert into nebula_graph.import_chunks(id,kind,content_hash,bytes,records)
  values(id,kind,encode(sha256(convert_to(body,'UTF8')),'hex'),octet_length(body),n);
$$;
select pg_temp.slot('nodes-0','nodes',
  '{"element_id":"n1","labels":["Idea"],"properties":{"id":"idea-1","owner_id":"owner-mvp","payload_json":"{\"title\":\"架空\"}","search_embedding":[0.1,0.2]},"record_type":"node"}'||chr(10)||
  '{"element_id":"n2","labels":["Asset"],"properties":{"id":"asset-1","owner_id":"owner-mvp","egress_policy":"local_only","private_notes":"synthetic private"},"record_type":"node"}'||chr(10),2);
select pg_temp.slot('relationships-0','relationships',
  '{"element_id":"r1","start_node_element_id":"n1","end_node_element_id":"n2","properties":{},"record_type":"relationship","type":"REUSES"}'||chr(10),1);
select pg_temp.slot('relationships-1','relationships',
  '{"element_id":"bad-r","start_node_element_id":"n1","end_node_element_id":"absent","properties":{},"record_type":"relationship","type":"REUSES"}'||chr(10),1);
select pg_temp.slot('nodes-1','nodes',
  '{"element_id":"n3","labels":[],"properties":{},"record_type":"node"}'||chr(10)||
  '{"element_id":"n4","labels":[],"record_type":"node"}'||chr(10),2);
select pg_temp.slot('nodes-2','nodes','{"element_id":"dup","labels":[],"properties":{},"record_type":"node"}'||chr(10)||'{"element_id":"dup","labels":[],"properties":{},"record_type":"node"}'||chr(10),2);
select pg_temp.slot('indexes-0','indexes','{"name":"分類A","create_statement":"synthetic only"}'||chr(10)||'{"name":"分類あ","create_statement":"synthetic only"}'||chr(10),2);
select pg_temp.slot('constraints-0','constraints','{"name":"制約","create_statement":"synthetic only"}'||chr(10),1);
select pg_temp.expect(not has_table_privilege('service_role','nebula_graph.nodes','SELECT'));
select pg_temp.expect(not has_schema_privilege('service_role','nebula_graph','USAGE'));
select pg_temp.expect(not has_function_privilege('service_role','nebula_graph.import_chunk(text,text)','EXECUTE'));
select pg_temp.expect(not has_table_privilege('anon','nebula_graph.nodes','SELECT'));
select pg_temp.expect(not has_table_privilege('authenticated','nebula_graph.nodes','SELECT'));
set local role nebula_graph_importer;
select pg_temp.expect(not has_table_privilege(current_user,'public.unrelated_migration_guard','SELECT'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.nodes','UPDATE'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.nodes','DELETE'));
do $$ declare body text; result jsonb; begin
  body:='{"element_id":"n1","labels":["Idea"],"properties":{"id":"idea-1","owner_id":"owner-mvp","payload_json":"{\"title\":\"架空\"}","search_embedding":[0.1,0.2]},"record_type":"node"}'||chr(10)||
    '{"element_id":"n2","labels":["Asset"],"properties":{"id":"asset-1","owner_id":"owner-mvp","egress_policy":"local_only","private_notes":"synthetic private"},"record_type":"node"}'||chr(10);
  result:=nebula_graph.import_chunk('nodes-0',body);
  perform pg_temp.expect(result->>'records'='2' and result->>'replayed'='false');
  result:=nebula_graph.import_chunk('nodes-0',body);
  perform pg_temp.expect(result->>'replayed'='true');
  begin perform nebula_graph.import_chunk('nodes-0',body||'x'); raise exception 'bad hash accepted'; exception when invalid_parameter_value then null; end;
end $$;
select pg_temp.expect((select count(*)=2 from nebula_graph.nodes));
select pg_temp.expect((select record->'properties'->>'private_notes'='synthetic private' from nebula_graph.nodes where element_id='n2'));
select pg_temp.expect((select record->'properties'->>'payload_json'='{"title":"架空"}' from nebula_graph.nodes where element_id='n1'));
select nebula_graph.import_chunk('relationships-0',
  '{"element_id":"r1","start_node_element_id":"n1","end_node_element_id":"n2","properties":{},"record_type":"relationship","type":"REUSES"}'||chr(10));
do $$ begin
  begin
    perform nebula_graph.import_chunk('relationships-1','{"element_id":"bad-r","start_node_element_id":"n1","end_node_element_id":"absent","properties":{},"record_type":"relationship","type":"REUSES"}'||chr(10));
    raise exception 'missing endpoint accepted';
  exception when invalid_parameter_value then null; end;
  begin
    perform nebula_graph.import_chunk('nodes-1','{"element_id":"n3","labels":[],"properties":{},"record_type":"node"}'||chr(10)||'{"element_id":"n4","labels":[],"record_type":"node"}'||chr(10));
    raise exception 'partial malformed chunk accepted';
  exception when invalid_parameter_value then null; end;
end $$;
select pg_temp.expect((select count(*)=2 from nebula_graph.nodes));
select pg_temp.expect((select count(*)=1 from nebula_graph.relationships));
select pg_temp.expect((select not bool_or(applied) from nebula_graph.import_chunks where id in ('nodes-1','relationships-1')));
do $$ begin
  begin perform nebula_graph.import_chunk('nodes-2','{"element_id":"dup","labels":[],"properties":{},"record_type":"node"}'||chr(10)||'{"element_id":"dup","labels":[],"properties":{},"record_type":"node"}'||chr(10));
    raise exception 'duplicate row accepted'; exception when invalid_parameter_value then null; end;
end $$;
select pg_temp.expect((select count(*)=2 from nebula_graph.nodes));
select nebula_graph.import_chunk('indexes-0','{"name":"分類A","create_statement":"synthetic only"}'||chr(10)||'{"name":"分類あ","create_statement":"synthetic only"}'||chr(10));
select nebula_graph.import_chunk('constraints-0','{"name":"制約","create_statement":"synthetic only"}'||chr(10));
select pg_temp.expect((select string_agg(raw_line,chr(10) order by name collate "C")||chr(10) = '{"name":"分類A","create_statement":"synthetic only"}'||chr(10)||'{"name":"分類あ","create_statement":"synthetic only"}'||chr(10) from nebula_graph.schema_definitions where import_chunk_id='indexes-0'));
reset role;
set local role anon;
do $$ begin
  begin perform 1 from nebula_graph.nodes; raise exception 'anon read accepted'; exception when insufficient_privilege then null; end;
end $$;
reset role;
set local role authenticated;
do $$ begin
  begin perform 1 from nebula_graph.relationships; raise exception 'authenticated read accepted'; exception when insufficient_privilege then null; end;
end $$;
reset role;
rollback;
