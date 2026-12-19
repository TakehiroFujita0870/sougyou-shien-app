-- Offline-only conversion. The old snapshot stays untouched, including retired
-- vector fields, superseded aggregate states, ephemeral locks and import metadata.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;
create table migration_map (
  owner_id text not null check(owner_id='owner-mvp'),
  source_table text not null, source_key text[] not null,
  source_hash bytea not null check(octet_length(source_hash)=32),
  disposition text not null check(disposition in ('projected','preserved','retained')),
  reason text not null, destination text not null, element_id text,
  original_digest bytea, projected_digest bytea,
  primary key(owner_id,source_table,source_key),
  check ((disposition='projected')=(original_digest is not null)
    and original_digest is not distinct from projected_digest)
);
select seal_version_table('nebula_graph.migration_map');

create function row_digest(obj jsonb) returns bytea language sql stable strict
set search_path=pg_catalog,pg_temp as $$
  select sha256(convert_to(obj::text,'UTF8'))
$$;

-- No view dependency on the frozen tables. This adapter is removed at retirement.
create function v1_manifest() returns table(
  source_table text,source_key text[],source_hash bytea,element_id text,reason text
) language plpgsql set search_path=pg_catalog,nebula_graph,pg_temp set timezone='UTC' as $$
begin
  return query
  with physical as (
    select 'nodes' t,array[x.element_id] k,row_digest(to_jsonb(x)-'record') h,x.element_id e,
      0::bigint seq,x.record r from nodes x
    union all select 'runtime_nodes',array[x.element_id],row_digest(to_jsonb(x)),x.element_id,0,x.record
      from runtime_nodes x
    union all select 'aggregate_snapshots',array[x.element_id,x.snapshot_sequence::text],
      row_digest(to_jsonb(x)),x.element_id,x.snapshot_sequence,x.record from aggregate_snapshots x
  )
  select t,k,h,e,case
    when r->'properties'->>'owner_id' is distinct from 'owner-mvp' then 'wrong_owner'
    when seq<max(seq) over(partition by e) then 'earlier_state'
    when r->'labels' in ('["FounderGraphAssertionFamilyLock"]','["FounderGraphJobQueueLock"]')
      and not (r->'properties' ?| array['id','node_type','payload_json']) then 'retired_lock'
    when exists(select from jsonb_object_keys(r->'properties') k where k~'^(embedding_|search_embedding($|_))')
      then 'node_with_archived_vectors'
    else 'node' end
  from physical
  union all select 'relationships',array[x.element_id],row_digest(to_jsonb(x)-'record'),x.element_id,'link'
    from relationships x
  union all select 'runtime_relationships',array[x.element_id],row_digest(to_jsonb(x)),x.element_id,'link'
    from runtime_relationships x
  union all select 'runtime_receipts',array[x.idempotency_key],row_digest(to_jsonb(x)),null,
    case when x.owner_id='owner-mvp' then 'receipt' else 'wrong_owner' end from runtime_receipts x
  union all select 'schema_definitions',array[x.kind,x.name],row_digest(to_jsonb(x)),null,'old_schema'
    from schema_definitions x
  union all select 'import_chunks',array[x.id],row_digest(to_jsonb(x)),null,'import_log' from import_chunks x;
end $$;

create function migrate_v1() returns bigint language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp set timezone='UTC' as $$
declare
  nodes_batch jsonb; edges_batch jsonb; prior bigint; expected bigint;
begin
  if current_setting('transaction_isolation') not in ('repeatable read','serializable') then
    raise check_violation using message='requires a consistent snapshot'; end if;
  perform pg_advisory_xact_lock(hashtextextended('nebula-write:owner-mvp',0));
  create temporary table nebula_physical on commit drop as select * from v1_manifest();
  select count(*) into expected from pg_temp.nebula_physical;
  select count(*) into prior from migration_map;
  if expected=0 or exists (select from pg_temp.nebula_physical where reason='wrong_owner')
    or exists (select from import_chunks where not applied)
    or exists (select from read_nodes n where
      n.record-array['element_id','record_type','properties','labels']<>'{}'::jsonb)
  then raise check_violation using message='invalid legacy snapshot'; end if;
  if prior>0 and (expected<>prior or exists (
    select from pg_temp.nebula_physical a full join migration_map b using(source_table,source_key)
    where a.source_hash is distinct from b.source_hash))
  then raise check_violation using message='snapshot changed since import'; end if;

  select prepare_nodes(coalesce(jsonb_agg(n.record),'[]'::jsonb)) into nodes_batch
  from read_nodes n join pg_temp.nebula_physical m using(element_id)
  where m.reason in ('node','node_with_archived_vectors');
  select coalesce(jsonb_agg(record),'[]'::jsonb) into edges_batch from read_relationships;
  if prior=0 then
    if exists(select from record_versions) or exists(select from operation_shapes)
      or exists(select from link_witnesses)
    then raise check_violation using message='nonempty destination'; end if;
    perform load_entities(nodes_batch);
    perform load_links(prepare_links(edges_batch));
  end if;

  -- Compare the projection independently of the source. JSON object key
  -- order and whitespace are immaterial, unlike element order and text bytes.
  create temporary table nebula_matches on commit drop as
  with incoming as (
    select 'node' t,x->>'element_id' e,x->>'kind' k,row_digest(x) h
    from jsonb_array_elements(nodes_batch) x
    union all select 'link',x->>'element_id','link_witnesses',row_digest(x)
      from jsonb_array_elements(edges_batch) x
  ), projected as (
    select 'node' t,p.element_id e,row_digest(to_jsonb(p.*)) h from typed_properties p
    union all select 'link',e.element_id,row_digest(e.record) from typed_relationships e
  )
  select t,e,k,a.h before_hash,b.h after_hash from incoming a full join projected b using(t,e);
  alter table pg_temp.nebula_matches add primary key(t,e);
  if exists(select from pg_temp.nebula_matches where before_hash is distinct from after_hash)
    or (select count(*) from pg_temp.nebula_matches)<>(select count(*) from pg_temp.nebula_physical
        where reason in ('node','node_with_archived_vectors','link')) then
    raise check_violation using message='projection does not match input'; end if;
  if prior=0 then
    insert into migration_map(owner_id,source_table,source_key,source_hash,disposition,reason,
                               destination,element_id,original_digest,projected_digest)
    select 'owner-mvp',p.source_table,p.source_key,p.source_hash,
      case when m.k is not null then 'projected' when p.reason='receipt' then 'retained' else 'preserved' end,
      p.reason,coalesce(m.k,p.source_table),p.element_id,m.before_hash,m.after_hash
    from pg_temp.nebula_physical p left join pg_temp.nebula_matches m on m.e=p.element_id and
      m.t=case when p.reason='link' then 'link' when p.reason in ('node','node_with_archived_vectors') then 'node' end;
  end if;
  if (select count(*) from migration_map)<>expected or exists(
    select from migration_map where reason in ('link','node','node_with_archived_vectors')
      and disposition<>'projected')
  then raise check_violation using message='unmapped record'; end if;
  drop table pg_temp.nebula_physical,pg_temp.nebula_matches;
  return expected;
end $$;
revoke all on function row_digest(jsonb),v1_manifest(),migrate_v1()
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
commit;
