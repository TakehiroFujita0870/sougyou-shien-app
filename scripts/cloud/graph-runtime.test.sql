-- Synthetic-only runtime contract test. Run in a disposable database after
-- graph-store.sql, graph-reader.sql, and graph-runtime.sql.
begin;
create function pg_temp.expect(ok boolean) returns void language plpgsql as $$
begin if ok is distinct from true then raise exception 'runtime contract assertion failed'; end if; end $$;

insert into nebula_graph.import_chunks(id,kind,content_hash,bytes,records,applied) values
  ('nodes-900001','nodes',repeat('0',64),1,2,true),
  ('relationships-900001','relationships',repeat('1',64),1,1,true);
insert into nebula_graph.nodes(element_id,import_chunk_id,raw_line) values
  ('rt-source-owner','nodes-900001','{"element_id":"rt-source-owner","labels":["Idea"],"properties":{"id":"rt-source-idea","owner_id":"owner-mvp","node_type":"idea"},"record_type":"node"}'),
  ('rt-source-other','nodes-900001','{"element_id":"rt-source-other","labels":["Idea"],"properties":{"id":"rt-other-idea","owner_id":"other-owner","node_type":"idea"},"record_type":"node"}');
insert into nebula_graph.relationships(element_id,import_chunk_id,source_element_id,target_element_id,raw_line)
  values('rt-source-edge','relationships-900001','rt-source-owner','rt-source-owner',
    '{"element_id":"rt-source-edge","start_node_element_id":"rt-source-owner","end_node_element_id":"rt-source-owner","properties":{"id":"rt-source-edge-id","owner_id":"owner-mvp"},"record_type":"relationship","type":"SELF_REFERENCE"}');

create temp table runtime_source_nodes_before as
  select element_id,import_chunk_id,raw_line from nebula_graph.nodes where element_id like 'rt-source-%';
create temp table runtime_source_edges_before as
  select element_id,import_chunk_id,source_element_id,target_element_id,raw_line
  from nebula_graph.relationships where element_id like 'rt-source-%';
create temp table runtime_import_chunks_before as
  select id,kind,content_hash,bytes,records,applied from nebula_graph.import_chunks where id like '%-900001';

-- Synthetic foreign-owner rows let the test verify read filtering as well as
-- writer-side rejection. The superuser inserts are rolled back at the end.
insert into nebula_graph.runtime_nodes(element_id,record) values
  ('rt-foreign-node','{"element_id":"rt-foreign-node","labels":["Idea"],"properties":{"id":"rt-runtime-asset","owner_id":"other-owner"},"record_type":"node"}');
insert into nebula_graph.runtime_receipts(owner_id,idempotency_key,operation,fingerprint,receipt) values
  ('other-owner','runtime-key-1','capture_asset',repeat('f',64),'{"operation":"capture_asset","target_id":"foreign"}');

select pg_temp.expect(not has_schema_privilege('anon','nebula_graph','USAGE'));
select pg_temp.expect(not has_schema_privilege('authenticated','nebula_graph','USAGE'));
select pg_temp.expect(not has_schema_privilege('service_role','nebula_graph','USAGE'));
select pg_temp.expect(not has_table_privilege('anon','nebula_graph.runtime_nodes','SELECT'));
select pg_temp.expect(not has_table_privilege('authenticated','nebula_graph.runtime_nodes','INSERT'));
select pg_temp.expect(not has_table_privilege('service_role','nebula_graph.runtime_receipts','SELECT'));
select pg_temp.expect(not has_table_privilege('anon','nebula_graph.read_nodes','SELECT'));

set local role nebula_graph_writer;
select pg_temp.expect(has_table_privilege(current_user,'nebula_graph.nodes','SELECT'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.nodes','INSERT'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.import_chunks','SELECT'));
select pg_temp.expect(has_table_privilege(current_user,'nebula_graph.runtime_nodes','INSERT'));
select pg_temp.expect(has_table_privilege(current_user,'nebula_graph.runtime_nodes','SELECT'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.runtime_nodes','UPDATE'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.runtime_nodes','DELETE'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.runtime_relationships','TRUNCATE'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.runtime_relationships','UPDATE'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.runtime_relationships','DELETE'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.runtime_receipts','UPDATE'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.runtime_receipts','DELETE'));
select pg_temp.expect(not exists(select 1 from nebula_graph.runtime_nodes where element_id='rt-foreign-node'));
select pg_temp.expect(not exists(select 1 from nebula_graph.runtime_receipts
  where owner_id='other-owner' and idempotency_key='runtime-key-1'));

insert into nebula_graph.runtime_receipts(owner_id,idempotency_key,operation,fingerprint,receipt) values
  ('owner-mvp','runtime-key-1','capture_asset',repeat('a',64),
   '{"operation":"capture_asset","target_id":"rt-runtime-node","target_type":"asset","revision":1,"idempotency_key":"runtime-key-1","replayed":false}');
insert into nebula_graph.runtime_nodes(element_id,record) values
  ('rt-runtime-node','{"element_id":"rt-runtime-node","labels":["Asset"],"properties":{"id":"rt-runtime-asset","owner_id":"owner-mvp","node_type":"asset","name":"Synthetic runtime asset"},"record_type":"node"}');
select pg_temp.expect(exists(select 1 from nebula_graph.read_nodes where element_id='rt-source-owner'));
select pg_temp.expect(exists(select 1 from nebula_graph.read_nodes where element_id='rt-runtime-node'));
insert into nebula_graph.runtime_relationships(element_id,record) values
  ('rt-runtime-edge','{"element_id":"rt-runtime-edge","start_node_element_id":"rt-source-owner","end_node_element_id":"rt-runtime-node","properties":{"id":"rt-runtime-edge-id","owner_id":"owner-mvp"},"record_type":"relationship","type":"REFERENCES"}');

do $$ begin
  begin
    insert into nebula_graph.runtime_nodes(element_id,record) values
      ('rt-wrong-owner','{"element_id":"rt-wrong-owner","labels":[],"properties":{"id":"rt-wrong-owner-id","owner_id":"other-owner"},"record_type":"node"}');
    raise exception 'foreign owner insert was accepted' using errcode='P0001';
  exception when insufficient_privilege then null;
  end;
  begin
    insert into nebula_graph.runtime_relationships(element_id,record) values
      ('rt-missing-endpoint','{"element_id":"rt-missing-endpoint","start_node_element_id":"rt-source-owner","end_node_element_id":"rt-absent","properties":{"id":"rt-missing-edge-id","owner_id":"owner-mvp"},"record_type":"relationship","type":"REFERENCES"}');
    raise exception 'missing endpoint insert was accepted' using errcode='P0001';
  exception when insufficient_privilege then null;
  end;
  begin
    insert into nebula_graph.runtime_relationships(element_id,record) values
      ('rt-cross-owner-edge','{"element_id":"rt-cross-owner-edge","start_node_element_id":"rt-source-owner","end_node_element_id":"rt-source-other","properties":{"id":"rt-cross-owner-edge-id","owner_id":"owner-mvp"},"record_type":"relationship","type":"REFERENCES"}');
    raise exception 'cross-owner endpoint insert was accepted' using errcode='P0001';
  exception when insufficient_privilege then null;
  end;
  begin
    insert into nebula_graph.runtime_nodes(element_id,record) values
      ('rt-duplicate-node-id','{"element_id":"rt-duplicate-node-id","labels":[],"properties":{"id":"rt-runtime-asset","owner_id":"owner-mvp"},"record_type":"node"}');
    raise exception 'duplicate owner node id was accepted' using errcode='P0001';
  exception when unique_violation then null;
  end;
  begin
    insert into nebula_graph.runtime_relationships(element_id,record) values
      ('rt-duplicate-edge-id','{"element_id":"rt-duplicate-edge-id","start_node_element_id":"rt-source-owner","end_node_element_id":"rt-runtime-node","properties":{"id":"rt-runtime-edge-id","owner_id":"owner-mvp"},"record_type":"relationship","type":"REFERENCES"}');
    raise exception 'duplicate owner relationship id was accepted' using errcode='P0001';
  exception when unique_violation then null;
  end;
  begin
    insert into nebula_graph.runtime_receipts(owner_id,idempotency_key,operation,fingerprint,receipt) values
      ('other-owner','foreign-write','capture_asset',repeat('d',64),'{"target_id":"foreign"}');
    raise exception 'foreign owner receipt insert was accepted' using errcode='P0001';
  exception when insufficient_privilege then null;
  end;
  begin
    insert into nebula_graph.runtime_receipts(owner_id,idempotency_key,operation,fingerprint,receipt) values
      ('owner-mvp','runtime-key-1','capture_asset',repeat('b',64),'{"target_id":"conflict"}');
    raise exception 'duplicate receipt key was accepted' using errcode='P0001';
  exception when unique_violation then null;
  end;
end $$;

-- A failed unit rolls its receipt and append back together.
do $$ begin
  begin
    insert into nebula_graph.runtime_receipts(owner_id,idempotency_key,operation,fingerprint,receipt) values
      ('owner-mvp','runtime-key-rollback','capture_asset',repeat('c',64),'{"target_id":"rolled-back"}');
    insert into nebula_graph.runtime_nodes(element_id,record) values
      ('rt-rolled-back-node','{"element_id":"rt-rolled-back-node","labels":[],"properties":{"id":"rt-rolled-back-id","owner_id":"owner-mvp"},"record_type":"node"}');
    raise exception 'synthetic rollback' using errcode='P0001';
  exception when sqlstate 'P0001' then null;
  end;
end $$;
select pg_temp.expect(not exists(select 1 from nebula_graph.runtime_receipts where idempotency_key='runtime-key-rollback'));
select pg_temp.expect(not exists(select 1 from nebula_graph.runtime_nodes where element_id='rt-rolled-back-node'));
select pg_temp.expect((select receipt->>'target_id'='rt-runtime-node' from nebula_graph.runtime_receipts
  where owner_id='owner-mvp' and idempotency_key='runtime-key-1'));
reset role;

set local role nebula_graph_reader;
select pg_temp.expect((select count(*)=2 from nebula_graph.read_nodes
  where element_id in ('rt-source-owner','rt-runtime-node')));
select pg_temp.expect(not exists(select 1 from nebula_graph.read_nodes
  where element_id in ('rt-source-other','rt-foreign-node')));
select pg_temp.expect((select count(*)=2 from nebula_graph.read_relationships
  where element_id in ('rt-source-edge','rt-runtime-edge')));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.runtime_nodes','INSERT'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.runtime_receipts','SELECT'));
reset role;

select pg_temp.expect(not exists(
  (select element_id,import_chunk_id,raw_line from nebula_graph.nodes where element_id like 'rt-source-%'
    except select element_id,import_chunk_id,raw_line from runtime_source_nodes_before)
  union all
  (select element_id,import_chunk_id,raw_line from runtime_source_nodes_before
    except select element_id,import_chunk_id,raw_line from nebula_graph.nodes where element_id like 'rt-source-%')));
select pg_temp.expect(not exists(
  (select element_id,import_chunk_id,source_element_id,target_element_id,raw_line
    from nebula_graph.relationships where element_id like 'rt-source-%'
    except select element_id,import_chunk_id,source_element_id,target_element_id,raw_line from runtime_source_edges_before)
  union all
  (select element_id,import_chunk_id,source_element_id,target_element_id,raw_line from runtime_source_edges_before
    except select element_id,import_chunk_id,source_element_id,target_element_id,raw_line
    from nebula_graph.relationships where element_id like 'rt-source-%')));
select pg_temp.expect(not exists(
  (select id,kind,content_hash,bytes,records,applied from nebula_graph.import_chunks where id like '%-900001'
    except select id,kind,content_hash,bytes,records,applied from runtime_import_chunks_before)
  union all
  (select id,kind,content_hash,bytes,records,applied from runtime_import_chunks_before
    except select id,kind,content_hash,bytes,records,applied from nebula_graph.import_chunks where id like '%-900001')));
rollback;
