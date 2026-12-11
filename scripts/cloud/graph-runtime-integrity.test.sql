-- Synthetic-only runtime identity and aggregate sequence contracts.
-- Run after graph-store, graph-reader, graph-runtime, graph-aggregate,
-- and graph-runtime-integrity in an isolated PostgreSQL 17 database.
begin;
create function pg_temp.expect(ok boolean) returns void language plpgsql as $$
begin if ok is distinct from true then raise exception 'runtime integrity assertion failed'; end if; end $$;
create function pg_temp.expect_runtime_node_rejected(p_element_id text,p_record jsonb)
returns void language plpgsql as $$
begin
  begin
    insert into nebula_graph.runtime_nodes(element_id,record) values(p_element_id,p_record);
  exception when insufficient_privilege then return;
  end;
  raise exception 'raw/runtime node collision was accepted' using errcode='P0001';
end $$;
create function pg_temp.expect_runtime_edge_rejected(p_element_id text,p_record jsonb)
returns void language plpgsql as $$
begin
  begin
    insert into nebula_graph.runtime_relationships(element_id,record) values(p_element_id,p_record);
  exception when insufficient_privilege then return;
  end;
  raise exception 'raw/runtime edge collision was accepted' using errcode='P0001';
end $$;
create function pg_temp.expect_runtime_node_format_rejected(p_element_id text,p_record jsonb)
returns void language plpgsql as $$
begin
  begin
    insert into nebula_graph.runtime_nodes(element_id,record) values(p_element_id,p_record);
  exception when check_violation then return;
  end;
  raise exception 'invalid runtime node identity was accepted' using errcode='P0001';
end $$;
create function pg_temp.expect_runtime_edge_format_rejected(p_element_id text,p_record jsonb)
returns void language plpgsql as $$
begin
  begin
    insert into nebula_graph.runtime_relationships(element_id,record) values(p_element_id,p_record);
  exception when check_violation then return;
  end;
  raise exception 'invalid runtime edge identity was accepted' using errcode='P0001';
end $$;
create function pg_temp.expect_sequence_rejected(p_element_id text,p_sequence bigint,p_record jsonb)
returns void language plpgsql as $$
begin
  begin
    insert into nebula_graph.aggregate_snapshots(element_id,snapshot_sequence,record)
      values(p_element_id,p_sequence,p_record);
  exception when check_violation then return;
  end;
  raise exception 'stale or gapped aggregate sequence was accepted' using errcode='P0001';
end $$;
create function pg_temp.expect_snapshot_rejected(p_element_id text,p_sequence bigint,p_record jsonb)
returns void language plpgsql as $$
begin
  begin
    insert into nebula_graph.aggregate_snapshots(element_id,snapshot_sequence,record)
      values(p_element_id,p_sequence,p_record);
  exception when insufficient_privilege or check_violation then return;
  end;
  raise exception 'immutable or invalid aggregate snapshot was accepted' using errcode='P0001';
end $$;
create function pg_temp.expect_raw_node_rejected(p_element_id text)
returns void language plpgsql as $$
begin
  begin
    insert into nebula_graph.nodes(element_id,import_chunk_id,raw_line) values
      (p_element_id,'nodes-900401',jsonb_build_object(
        'element_id',p_element_id,'labels',jsonb_build_array('Source'),
        'properties',jsonb_build_object('id','foreign-runtime-collision-id',
          'owner_id','other-owner','node_type','source','revision',1),
        'record_type','node')::text);
  exception when check_violation then return;
  end;
  raise exception 'foreign raw node used a reserved runtime identity' using errcode='P0001';
end $$;
create function pg_temp.expect_raw_edge_rejected(p_element_id text)
returns void language plpgsql as $$
begin
  begin
    insert into nebula_graph.relationships(element_id,import_chunk_id,source_element_id,target_element_id,raw_line)
      values(p_element_id,'relationships-900401','integrity-source','integrity-idea',
        jsonb_build_object('element_id',p_element_id,'start_node_element_id','integrity-source',
          'end_node_element_id','integrity-idea','properties',jsonb_build_object(
            'id','foreign-runtime-collision-edge-id','owner_id','other-owner'),
          'record_type','relationship','type','REFERENCES')::text);
  exception when check_violation then return;
  end;
  raise exception 'foreign raw edge used a reserved runtime identity' using errcode='P0001';
end $$;

insert into nebula_graph.import_chunks(id,kind,content_hash,bytes,records,applied) values
  ('nodes-900401','nodes',repeat('4',64),1,3,true),
  ('relationships-900401','relationships',repeat('5',64),1,1,true);
insert into nebula_graph.nodes(element_id,import_chunk_id,raw_line) values
  ('integrity-source','nodes-900401','{"element_id":"integrity-source","labels":["Source"],"properties":{"id":"integrity-source-id","owner_id":"owner-mvp","node_type":"source","revision":1},"record_type":"node"}'),
  ('integrity-idea','nodes-900401','{"element_id":"integrity-idea","labels":["Idea"],"properties":{"id":"integrity-idea-id","owner_id":"owner-mvp","node_type":"idea","revision":1},"record_type":"node"}'),
  ('integrity-job','nodes-900401','{"element_id":"integrity-job","labels":["FounderGraphJob"],"properties":{"id":"integrity-job-id","owner_id":"owner-mvp","node_type":"graph_job","version":1,"state":"pending"},"record_type":"node"}');
insert into nebula_graph.relationships(element_id,import_chunk_id,source_element_id,target_element_id,raw_line)
values('integrity-edge','relationships-900401','integrity-source','integrity-idea',
  '{"element_id":"integrity-edge","start_node_element_id":"integrity-source","end_node_element_id":"integrity-idea","properties":{"id":"integrity-edge-id","owner_id":"owner-mvp"},"record_type":"relationship","type":"REFERENCES"}');

select pg_temp.expect_raw_node_rejected(
  'runtime-node:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa');
select pg_temp.expect_raw_edge_rejected(
  'runtime-relationship:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb');
select pg_temp.expect_runtime_node_format_rejected('integrity-runtime-invalid-node',
  '{"element_id":"integrity-runtime-invalid-node","labels":["Asset"],"properties":{"id":"integrity-runtime-invalid-node-id","owner_id":"owner-mvp","node_type":"asset"},"record_type":"node"}');
select pg_temp.expect_runtime_edge_format_rejected('integrity-runtime-invalid-edge',
  '{"element_id":"integrity-runtime-invalid-edge","start_node_element_id":"integrity-source","end_node_element_id":"integrity-idea","properties":{"id":"integrity-runtime-invalid-edge-id","owner_id":"owner-mvp"},"record_type":"relationship","type":"REFERENCES"}');

select pg_temp.expect(not has_function_privilege('anon','nebula_graph.enforce_aggregate_snapshot_sequence()','EXECUTE'));
select pg_temp.expect(not has_function_privilege('authenticated','nebula_graph.enforce_aggregate_snapshot_sequence()','EXECUTE'));
select pg_temp.expect(not has_function_privilege('service_role','nebula_graph.enforce_aggregate_snapshot_sequence()','EXECUTE'));
select pg_temp.expect(not has_function_privilege('nebula_graph_reader','nebula_graph.enforce_aggregate_snapshot_sequence()','EXECUTE'));
select pg_temp.expect(has_function_privilege('nebula_graph_writer','nebula_graph.enforce_aggregate_snapshot_sequence()','EXECUTE'));
select pg_temp.expect(not (select prosecdef from pg_proc
  where oid='nebula_graph.enforce_aggregate_snapshot_sequence()'::regprocedure));

set local role nebula_graph_writer;
select pg_temp.expect(has_table_privilege(current_user,'nebula_graph.runtime_nodes','INSERT'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.runtime_nodes','UPDATE'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.runtime_nodes','DELETE'));
select pg_temp.expect(has_table_privilege(current_user,'nebula_graph.aggregate_snapshots','INSERT'));
select pg_temp.expect(has_table_privilege(current_user,'nebula_graph.aggregate_snapshots','SELECT'));

select pg_temp.expect_runtime_node_rejected('runtime-node:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee',
  '{"element_id":"runtime-node:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","labels":["Asset"],"properties":{"id":"integrity-source-id","owner_id":"owner-mvp","node_type":"asset"},"record_type":"node"}');
select pg_temp.expect_runtime_edge_rejected('runtime-relationship:ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff',
  '{"element_id":"runtime-relationship:ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff","start_node_element_id":"integrity-source","end_node_element_id":"integrity-idea","properties":{"id":"integrity-edge-id","owner_id":"owner-mvp"},"record_type":"relationship","type":"REFERENCES"}');

insert into nebula_graph.runtime_nodes(element_id,record) values
  ('runtime-node:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc','{"element_id":"runtime-node:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc","labels":["Asset"],"properties":{"id":"integrity-runtime-asset-id","owner_id":"owner-mvp","node_type":"asset"},"record_type":"node"}');
insert into nebula_graph.runtime_relationships(element_id,record) values
  ('runtime-relationship:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd','{"element_id":"runtime-relationship:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd","start_node_element_id":"integrity-source","end_node_element_id":"runtime-node:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc","properties":{"id":"integrity-runtime-edge-id","owner_id":"owner-mvp"},"record_type":"relationship","type":"REFERENCES"}');

-- The second row for one element must see the first row from this same INSERT.
insert into nebula_graph.aggregate_snapshots(element_id,snapshot_sequence,record) values
  ('integrity-source',1,'{"element_id":"integrity-source","labels":["Source"],"properties":{"id":"integrity-source-id","owner_id":"owner-mvp","node_type":"source","revision":2},"record_type":"node"}'),
  ('integrity-source',2,'{"element_id":"integrity-source","labels":["Source"],"properties":{"id":"integrity-source-id","owner_id":"owner-mvp","node_type":"source","revision":3},"record_type":"node"}'),
  ('integrity-job',1,'{"element_id":"integrity-job","labels":["FounderGraphJob"],"properties":{"id":"integrity-job-id","owner_id":"owner-mvp","node_type":"graph_job","version":2,"state":"leased"},"record_type":"node"}'),
  ('integrity-job',2,'{"element_id":"integrity-job","labels":["FounderGraphJob"],"properties":{"id":"integrity-job-id","owner_id":"owner-mvp","node_type":"graph_job","version":3,"state":"succeeded"},"record_type":"node"}');

select pg_temp.expect_sequence_rejected('integrity-source',4,
  '{"element_id":"integrity-source","labels":["Source"],"properties":{"id":"integrity-source-id","owner_id":"owner-mvp","node_type":"source","revision":4},"record_type":"node"}');
insert into nebula_graph.aggregate_snapshots(element_id,snapshot_sequence,record) values
  ('integrity-source',3,'{"element_id":"integrity-source","labels":["Source"],"properties":{"id":"integrity-source-id","owner_id":"owner-mvp","node_type":"source","revision":4},"record_type":"node"}');
select pg_temp.expect_sequence_rejected('integrity-source',2,
  '{"element_id":"integrity-source","labels":["Source"],"properties":{"id":"integrity-source-id","owner_id":"owner-mvp","node_type":"source","revision":5},"record_type":"node"}');
select pg_temp.expect_snapshot_rejected('runtime-node:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc',1,
  '{"element_id":"runtime-node:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc","labels":["Asset"],"properties":{"id":"integrity-runtime-asset-id","owner_id":"owner-mvp","node_type":"asset","revision":1},"record_type":"node"}');
select pg_temp.expect_snapshot_rejected('integrity-source',4,
  '{"element_id":"integrity-source","labels":["Source"],"properties":{"id":"integrity-source-id","owner_id":"other-owner","node_type":"source","revision":5},"record_type":"node"}');
select pg_temp.expect((select record->'properties'->>'revision'='4'
  from nebula_graph.read_nodes where element_id='integrity-source'));
select pg_temp.expect((select record->'properties'->>'state'='succeeded'
  from nebula_graph.read_nodes where element_id='integrity-job'));
select pg_temp.expect((select count(*)=3 from nebula_graph.aggregate_snapshots
  where element_id='integrity-source'));
select pg_temp.expect(exists(select 1 from nebula_graph.read_nodes where element_id='integrity-job'));
select pg_temp.expect(exists(select 1 from nebula_graph.read_relationships
  where element_id='runtime-relationship:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd'));
reset role;

set local role nebula_graph_reader;
select pg_temp.expect((select record->'properties'->>'revision'='4'
  from nebula_graph.read_nodes where element_id='integrity-source'));
select pg_temp.expect((select record->'properties'->>'state'='succeeded'
  from nebula_graph.read_nodes where element_id='integrity-job'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.aggregate_snapshots','INSERT'));
select pg_temp.expect(not has_function_privilege(current_user,'nebula_graph.enforce_aggregate_snapshot_sequence()','EXECUTE'));
reset role;

rollback;
