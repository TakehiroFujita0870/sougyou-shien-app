-- Verified twice, with old-only rows, stale inputs and silent field loss.
begin isolation level repeatable read;
set local search_path=nebula_graph,pg_catalog,pg_temp;
create function pg_temp.import_rejected() returns void language plpgsql as $$
begin
  perform migrate_v1();
  raise exception 'unexpected import acceptance';
exception when check_violation then null;
end $$;
insert into import_chunks values ('nodes-00','nodes',repeat('a',64),500,3,true);
insert into nodes(element_id,import_chunk_id,raw_line) values ('retired','nodes-00',
  '{"record_type":"node","element_id":"retired","labels":["FounderGraphJobQueueLock"],
    "properties":{"owner_id":"owner-mvp","version":1}}');
insert into nodes(element_id,import_chunk_id,raw_line)
select 'original','nodes-00',jsonb_build_object(
  'element_id','original','record_type','node','labels',array['Idea'],
  'properties',jsonb_build_object('owner_id','owner-mvp','id','original','node_type','idea',
    'revision',0,'status','draft','egress_policy','local_only','embedding_e5base_model_id','old',
    'payload_json','{"owner_id":"owner-mvp","id":"original","revision":0,"title":"初稿",
      "status":"draft","egress_policy":"local_only","created_at":"2030-01-01T00:00:00Z"}'))::text;
insert into nodes(element_id,import_chunk_id,raw_line)
select 'basis','nodes-00',jsonb_build_object(
  'element_id','basis','record_type','node','labels',array['Claim'],
  'properties',jsonb_build_object('owner_id','owner-mvp','id','basis','node_type','claim',
    'revision',0,'status','active','egress_policy','shareable',
    'payload_json','{"owner_id":"owner-mvp","id":"basis","revision":0,"text":"合成",
      "status":"active","egress_policy":"shareable","claim_type":"fact","confidence":1.00,
      "created_at":"2030-01-01T00:00:00Z"}'))::text;
insert into runtime_receipts(owner_id,idempotency_key,operation,fingerprint,receipt)
  values ('owner-mvp','once','test',repeat('b',64),'{}');
savepoint foreign_input;
insert into runtime_receipts(owner_id,idempotency_key,operation,fingerprint,receipt)
  values ('other','once','test',repeat('b',64),'{}');
select pg_temp.import_rejected();
rollback to foreign_input;

-- A value the inverse projection could not represent must stop the transaction.
savepoint unexpected_key;
update nodes set raw_line=jsonb_set(record,'{properties,new_legacy_field}','1')::text where element_id='basis';
select pg_temp.import_rejected();
rollback to unexpected_key;
select migrate_v1();
set constraints all immediate;
set constraints all deferred;
select migrate_v1();
do $$ begin
  if (select count(*) from migration_map)<>5
    or (select count(*) from record_shapes)<>2
    or (select count(*) from migration_map where reason='retired_lock')<>1
    or (select count(*) from migration_map where reason='node_with_archived_vectors')<>1
    or (select count(*) from migration_map where disposition='retained')<>1
    or (select v->>'confidence' from typed_properties where id='basis') is distinct from '1.00'
    or exists(select from migration_map where original_digest is distinct from projected_digest)
  then raise exception 'bad correspondence'; end if;
end $$;
update nodes set raw_line=replace(raw_line,'初稿','差替') where element_id='original';
select pg_temp.import_rejected();
rollback;
