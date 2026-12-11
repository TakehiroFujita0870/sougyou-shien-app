-- Synthetic-only overlay contract test. Run in a disposable PostgreSQL 17
-- database after graph-store, graph-reader, graph-runtime, graph-aggregate,
-- and graph-runtime-integrity.
begin;
create function pg_temp.expect(ok boolean) returns void language plpgsql as $$
begin if ok is distinct from true then raise exception 'aggregate contract assertion failed'; end if; end $$;
create function pg_temp.expect_snapshot_rejected(p_element_id text,p_sequence bigint,p_record jsonb)
returns void language plpgsql as $$
begin
  begin
    insert into nebula_graph.aggregate_snapshots(element_id,snapshot_sequence,record)
      values(p_element_id,p_sequence,p_record);
  exception when insufficient_privilege or check_violation then return;
  end;
  raise exception 'invalid aggregate snapshot was accepted' using errcode='P0001';
end $$;

insert into nebula_graph.import_chunks(id,kind,content_hash,bytes,records,applied) values
  ('nodes-900301','nodes',repeat('a',64),1,5,true),
  ('relationships-900301','relationships',repeat('b',64),1,1,true);
insert into nebula_graph.nodes(element_id,import_chunk_id,raw_line) values
  ('agg-source','nodes-900301','{"element_id":"agg-source","labels":["Source"],"properties":{"id":"agg-source-id","owner_id":"owner-mvp","node_type":"source","revision":4},"record_type":"node"}'),
  ('agg-campaign','nodes-900301','{"element_id":"agg-campaign","labels":["ResearchCampaign"],"properties":{"id":"agg-campaign-id","owner_id":"owner-mvp","node_type":"research_campaign","version":4},"record_type":"node"}'),
  ('agg-job','nodes-900301','{"element_id":"agg-job","labels":["FounderGraphJob"],"properties":{"id":"agg-job-id","owner_id":"owner-mvp","node_type":"graph_job","version":1,"state":"pending"},"record_type":"node"}'),
  ('agg-idea','nodes-900301','{"element_id":"agg-idea","labels":["Idea"],"properties":{"id":"agg-idea-id","owner_id":"owner-mvp","node_type":"idea","revision":1},"record_type":"node"}'),
  ('agg-foreign-source','nodes-900301','{"element_id":"agg-foreign-source","labels":["Source"],"properties":{"id":"agg-foreign-source-id","owner_id":"other-owner","node_type":"source","revision":1},"record_type":"node"}');
insert into nebula_graph.relationships(element_id,import_chunk_id,source_element_id,target_element_id,raw_line)
values('agg-source-edge','relationships-900301','agg-source','agg-idea',
  '{"element_id":"agg-source-edge","start_node_element_id":"agg-source","end_node_element_id":"agg-idea","properties":{"id":"agg-source-edge-id","owner_id":"owner-mvp"},"record_type":"relationship","type":"REFERENCES"}');

create temp table aggregate_nodes_before as
  select element_id,import_chunk_id,raw_line from nebula_graph.nodes where element_id like 'agg-%';
create temp table aggregate_edges_before as
  select element_id,import_chunk_id,source_element_id,target_element_id,raw_line
  from nebula_graph.relationships where element_id like 'agg-%';
-- A privileged synthetic row proves fixed-owner RLS filters snapshot reads.
insert into nebula_graph.aggregate_snapshots(element_id,snapshot_sequence,record) values
  ('agg-foreign-source',1,'{"element_id":"agg-foreign-source","labels":["Source"],"properties":{"id":"agg-foreign-source-id","owner_id":"other-owner","node_type":"source","revision":2},"record_type":"node"}');

select pg_temp.expect(not has_table_privilege('anon','nebula_graph.aggregate_snapshots','SELECT')
  and not has_table_privilege('anon','nebula_graph.aggregate_snapshots','INSERT')
  and not has_table_privilege('anon','nebula_graph.base_nodes','SELECT')
  and not has_table_privilege('anon','nebula_graph.read_nodes','SELECT'));
select pg_temp.expect(not has_table_privilege('authenticated','nebula_graph.aggregate_snapshots','SELECT')
  and not has_table_privilege('authenticated','nebula_graph.aggregate_snapshots','INSERT')
  and not has_table_privilege('authenticated','nebula_graph.base_nodes','SELECT')
  and not has_table_privilege('authenticated','nebula_graph.read_nodes','SELECT'));
select pg_temp.expect(not has_table_privilege('service_role','nebula_graph.aggregate_snapshots','SELECT')
  and not has_table_privilege('service_role','nebula_graph.aggregate_snapshots','INSERT')
  and not has_table_privilege('service_role','nebula_graph.base_nodes','SELECT')
  and not has_table_privilege('service_role','nebula_graph.read_nodes','SELECT'));
select pg_temp.expect(to_regclass('nebula_graph.runtime_nodes_owner_id_unique') is not null);

set local role nebula_graph_writer;
select pg_temp.expect(has_table_privilege(current_user,'nebula_graph.aggregate_snapshots','SELECT'));
select pg_temp.expect(has_table_privilege(current_user,'nebula_graph.aggregate_snapshots','INSERT'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.aggregate_snapshots','UPDATE'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.aggregate_snapshots','DELETE'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.aggregate_snapshots','TRUNCATE'));
insert into nebula_graph.runtime_nodes(element_id,record) values
  ('runtime-node:1111111111111111111111111111111111111111111111111111111111111111','{"element_id":"runtime-node:1111111111111111111111111111111111111111111111111111111111111111","labels":["Asset"],"properties":{"id":"agg-runtime-node-id","owner_id":"owner-mvp","node_type":"asset"},"record_type":"node"}');
select pg_temp.expect(exists(select 1 from nebula_graph.read_nodes where element_id='runtime-node:1111111111111111111111111111111111111111111111111111111111111111'));
do $$ begin
  begin
    insert into nebula_graph.runtime_nodes(element_id,record) values
      ('runtime-node:2222222222222222222222222222222222222222222222222222222222222222','{"element_id":"runtime-node:2222222222222222222222222222222222222222222222222222222222222222","labels":["Asset"],"properties":{"id":"agg-runtime-node-id","owner_id":"owner-mvp","node_type":"asset"},"record_type":"node"}');
    raise exception 'runtime owner/id uniqueness was accepted as duplicate' using errcode='P0001';
  exception when unique_violation or check_violation then null;
  end;
end $$;
select pg_temp.expect(not exists(select 1 from nebula_graph.base_nodes where element_id='agg-foreign-source'));
select pg_temp.expect(not exists(select 1 from nebula_graph.aggregate_snapshots where element_id='agg-foreign-source'));
select pg_temp.expect((select record->'properties'->>'revision'='4'
  from nebula_graph.read_nodes where element_id='agg-source'));

insert into nebula_graph.aggregate_snapshots(element_id,snapshot_sequence,record) values
  ('agg-source',1,'{"element_id":"agg-source","labels":["Source"],"properties":{"id":"agg-source-id","owner_id":"owner-mvp","node_type":"source","revision":5},"record_type":"node"}'),
  ('agg-source',2,'{"element_id":"agg-source","labels":["Source"],"properties":{"id":"agg-source-id","owner_id":"owner-mvp","node_type":"source","revision":6},"record_type":"node"}'),
  ('agg-campaign',1,'{"element_id":"agg-campaign","labels":["ResearchCampaign"],"properties":{"id":"agg-campaign-id","owner_id":"owner-mvp","node_type":"research_campaign","version":5},"record_type":"node"}'),
  ('agg-job',1,'{"element_id":"agg-job","labels":["FounderGraphJob"],"properties":{"id":"agg-job-id","owner_id":"owner-mvp","node_type":"graph_job","version":2,"state":"leased"},"record_type":"node"}'),
  ('agg-job',2,'{"element_id":"agg-job","labels":["FounderGraphJob"],"properties":{"id":"agg-job-id","owner_id":"owner-mvp","node_type":"graph_job","version":3,"state":"succeeded"},"record_type":"node"}');

select pg_temp.expect((select count(*)=1 from nebula_graph.read_nodes
  where record->'properties'->>'id'='agg-source-id'));
select pg_temp.expect((select record->'properties'->>'revision'='6'
  from nebula_graph.read_nodes where element_id='agg-source'));
select pg_temp.expect((select record->'properties'->>'version'='5'
  from nebula_graph.read_nodes where element_id='agg-campaign'));
select pg_temp.expect((select record->'properties'->>'state'='succeeded'
  from nebula_graph.read_nodes where element_id='agg-job'));
select pg_temp.expect((select source_element_id='agg-source' and target_element_id='agg-idea'
  from nebula_graph.read_relationships where element_id='agg-source-edge'));
select pg_temp.expect((select b.record->'properties'->>'revision'='4'
  from nebula_graph.base_nodes b where b.element_id='agg-source'));

do $$ begin
  begin
    insert into nebula_graph.aggregate_snapshots(element_id,snapshot_sequence,record) values
      ('agg-source',2,'{"element_id":"agg-source","labels":["Source"],"properties":{"id":"agg-source-id","owner_id":"owner-mvp","node_type":"source","revision":7},"record_type":"node"}');
    raise exception 'duplicate aggregate sequence was accepted' using errcode='P0001';
  exception when unique_violation or check_violation then null;
  end;
end $$;

select pg_temp.expect_snapshot_rejected('agg-idea',1,
  '{"element_id":"agg-idea","labels":["Idea"],"properties":{"id":"agg-idea-id","owner_id":"owner-mvp","node_type":"idea","revision":2},"record_type":"node"}');
select pg_temp.expect_snapshot_rejected('agg-foreign-source',1,
  '{"element_id":"agg-foreign-source","labels":["Source"],"properties":{"id":"agg-foreign-source-id","owner_id":"other-owner","node_type":"source","revision":2},"record_type":"node"}');
select pg_temp.expect_snapshot_rejected('agg-source',3,
  '{"element_id":"agg-source","labels":["Source"],"properties":{"id":"agg-source-id","owner_id":"owner-mvp","node_type":"research_campaign","revision":7},"record_type":"node"}');
select pg_temp.expect_snapshot_rejected('agg-source',3,
  '{"element_id":"agg-source","labels":["Source","Unexpected"],"properties":{"id":"agg-source-id","owner_id":"owner-mvp","node_type":"source","revision":7},"record_type":"node"}');
select pg_temp.expect_snapshot_rejected('agg-source',3,
  '{"element_id":"agg-source","labels":["Source"],"properties":{"id":"changed-id","owner_id":"owner-mvp","node_type":"source","revision":7},"record_type":"node"}');

savepoint aggregate_atomic_unit;
insert into nebula_graph.runtime_receipts(owner_id,idempotency_key,operation,fingerprint,receipt)
values('owner-mvp','aggregate-rollback','capture_source',repeat('c',64),'{"target_id":"agg-source-id"}');
insert into nebula_graph.aggregate_snapshots(element_id,snapshot_sequence,record) values
  ('agg-source',3,'{"element_id":"agg-source","labels":["Source"],"properties":{"id":"agg-source-id","owner_id":"owner-mvp","node_type":"source","revision":7},"record_type":"node"}');
rollback to savepoint aggregate_atomic_unit;
select pg_temp.expect(not exists(select 1 from nebula_graph.runtime_receipts
  where idempotency_key='aggregate-rollback'));
select pg_temp.expect(not exists(select 1 from nebula_graph.aggregate_snapshots
  where element_id='agg-source' and snapshot_sequence=3));
select pg_temp.expect((select record->'properties'->>'revision'='6'
  from nebula_graph.read_nodes where element_id='agg-source'));
reset role;

set local role nebula_graph_reader;
select pg_temp.expect((select count(*)=5 from nebula_graph.aggregate_snapshots));
select pg_temp.expect((select record->'properties'->>'state'='succeeded'
  from nebula_graph.read_nodes where element_id='agg-job'));
select pg_temp.expect((select record->'properties'->>'revision'='6'
  from nebula_graph.read_nodes where element_id='agg-source'));
select pg_temp.expect(exists(select 1 from nebula_graph.read_nodes where element_id='runtime-node:1111111111111111111111111111111111111111111111111111111111111111'));
select pg_temp.expect(not exists(select 1 from nebula_graph.read_nodes where element_id='agg-foreign-source'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.aggregate_snapshots','INSERT'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.aggregate_snapshots','UPDATE'));
select pg_temp.expect(not has_table_privilege(current_user,'nebula_graph.aggregate_snapshots','DELETE'));
reset role;

select pg_temp.expect(not exists(
  (select element_id,import_chunk_id,raw_line from nebula_graph.nodes where element_id like 'agg-%'
    except select element_id,import_chunk_id,raw_line from aggregate_nodes_before)
  union all
  (select element_id,import_chunk_id,raw_line from aggregate_nodes_before
    except select element_id,import_chunk_id,raw_line from nebula_graph.nodes where element_id like 'agg-%')));
select pg_temp.expect(not exists(
  (select element_id,import_chunk_id,source_element_id,target_element_id,raw_line
    from nebula_graph.relationships where element_id like 'agg-%'
    except select element_id,import_chunk_id,source_element_id,target_element_id,raw_line from aggregate_edges_before)
  union all
  (select element_id,import_chunk_id,source_element_id,target_element_id,raw_line from aggregate_edges_before
    except select element_id,import_chunk_id,source_element_id,target_element_id,raw_line
    from nebula_graph.relationships where element_id like 'agg-%')));
rollback;
