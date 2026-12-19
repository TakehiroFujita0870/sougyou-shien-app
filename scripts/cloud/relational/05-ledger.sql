-- One transaction owns a batch. Keep field presence and identifiers, never a second business body.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;

create table record_shapes (
  owner_id text not null, id text not null, kind text not null,
  element_id text not null, labels text[] not null,
  outer_keys text[] not null, payload_keys text[] not null,
  outer_revision integer, null_node_type boolean not null, created_text text, updated_text text,
  command_fingerprint text, search_text text,
  primary key(owner_id,id), unique(owner_id,element_id),
  foreign key(owner_id,kind,id) references record_versions(owner_id,kind,id)
);
select seal_version_table('record_shapes');

create function prepare_nodes(records jsonb) returns jsonb
language plpgsql set search_path=pg_catalog,nebula_graph,pg_temp as $$
declare
  row_data jsonb; p jsonb; v jsonb; k text; tag text;
  inputs jsonb[] := '{}';
begin
  if jsonb_typeof(records) is distinct from 'array' then
    raise check_violation using message='invalid import batch'; end if;
  for row_data in select value from jsonb_array_elements(records)
  loop
    p:=row_data->'properties';
    select label into tag from jsonb_array_elements_text(row_data->'labels') label
      where label in ('IdeaBriefVersion','FounderGraphJob','FounderGraphAudit','FounderGraphHistory','FounderGraphCleanupAudit');
    k:=coalesce(p->>'node_type',case when tag='IdeaBriefVersion' then 'idea_brief_version' else tag end);
    if row_data->>'record_type' is distinct from 'node' or nullif(row_data->>'element_id','') is null
      or jsonb_typeof(row_data->'labels') is distinct from 'array'
      or p->>'owner_id' is distinct from 'owner-mvp' or nullif(p->>'id','') is null
      or k is null or k not in ('idea','asset','person','idea_brief_version','content_chunk',
        'source','source_revision','claim','evidence','facet','relation_assertion',
        'research_campaign','research_run','decision','FounderGraphJob','FounderGraphAudit','FounderGraphHistory','FounderGraphCleanupAudit')
      or (tag is not null and k<>case when tag='IdeaBriefVersion' then 'idea_brief_version' else tag end)
    then raise check_violation using message='invalid record identity'; end if;
    v:=(p->>'payload_json')::jsonb;
    if jsonb_typeof(v)='string' then v:=(v#>>'{}')::jsonb; end if;
    if k not like 'FounderGraph%' then
      if jsonb_typeof(v) is distinct from 'object' or v->>'owner_id' is distinct from p->>'owner_id'
         or v->>'id' is distinct from p->>'id'
         or (p ? 'status' and p->>'status' is distinct from v->>'status')
         or (p ? 'egress_policy' and p->>'egress_policy' is distinct from v->>'egress_policy')
         or (p ? 'supersedes_id' and p->>'supersedes_id' is distinct from v->>'supersedes_id')
         or (v ? 'revision' and (jsonb_typeof(v->'revision')<>'number'
             or p->'revision' is distinct from v->'revision'))
         or (k in ('asset','person') and not v ? 'revision' and (
             v ? 'supersedes_id' or p->>'supersedes_id' is not null
             or (p->>'revision' in ('0','1')) is not true))
      then raise check_violation using message='inconsistent version or disclosure'; end if;
      -- Old local embeddings are preserved in the source archive, never used as the active index.
      select jsonb_object_agg(key,value) into p from jsonb_each(p)
        where key<>'payload_json' and key!~'^(embedding_|search_embedding($|_))';
    end if;
    inputs:=array_append(inputs,jsonb_build_object(
      'owner_id',p->>'owner_id','id',p->>'id','kind',k,'p',p,'v',v,
      'element_id',row_data->>'element_id','labels',row_data->'labels'));
  end loop;
  return to_jsonb(inputs);
end $$;

create function load_ledger(batch jsonb) returns void
language plpgsql set search_path=pg_catalog,nebula_graph,pg_temp as $$
declare
  expected integer; written integer;
begin
  select count(*) into expected from jsonb_array_elements(batch) item
    where item->>'kind' not like 'FounderGraph%';
  -- Validate before following predecessor chains. A repeated id could form a loop
  -- reachable from a root and an already stored version must never be replaced.
  if exists (
    select 1 from jsonb_to_recordset(batch) n(owner_id text,id text,kind text,element_id text)
    group by grouping sets ((owner_id,id),(owner_id,element_id)) having count(*)>1
  ) or exists (
    select 1 from jsonb_to_recordset(batch) n(owner_id text,id text)
      join record_versions using(owner_id,id)
  ) then raise check_violation using message='duplicate record identity'; end if;
  -- Existing families can advance only from their current, matching predecessor.
  -- All rows of a first import may arrive in arbitrary order.
  with roots as (
    select n.owner_id,n.kind,n.v->>'supersedes_id' prev_id,(n.v->>'revision')::int rev
      from jsonb_to_recordset(batch) n(owner_id text,kind text,v jsonb)
      where n.kind in ('idea','asset','person','claim','idea_brief_version','relation_assertion','source_revision')
  )
  update record_versions v set is_head=false from roots r
    where (v.owner_id,v.kind,v.id)=(r.owner_id,r.kind,r.prev_id)
      and v.is_head and v.revision=r.rev-1;
  with recursive records as materialized (
    select owner_id,id,kind,v,
      case when kind in ('idea','asset','person','claim','idea_brief_version','relation_assertion','source_revision')
        then v->>'supersedes_id' end prev_id,
      case when kind in ('asset','person') and not v ? 'revision' then 1
           else (v->>'revision')::int end revision,
      case kind when 'idea_brief_version' then v->>'idea_lineage_root_id'
        when 'relation_assertion' then v->>'assertion_family_id'
        when 'source_revision' then v->>'source_id' end fixed_family
    from jsonb_to_recordset(batch) as n(owner_id text,id text,kind text,v jsonb)
    where kind not like 'FounderGraph%'
  ), tree(owner_id,id,kind,family_id) as (
    select r.owner_id,r.id,r.kind,coalesce(r.fixed_family,p.family_id,r.id)
    from records r left join record_versions p
      on (p.owner_id,p.kind,p.id)=(r.owner_id,r.kind,r.prev_id)
    where r.prev_id is null or (p.id is not null and p.revision+1=r.revision
      and not exists (select from record_versions c where c.owner_id=p.owner_id and c.prev_id=p.id))
    union all
    select r.owner_id,r.id,r.kind,t.family_id from records r join tree t
      on (r.owner_id,r.kind,r.prev_id)=(t.owner_id,t.kind,t.id)
  )
  insert into record_versions(owner_id,id,kind,family_id,revision,prev_id,is_head,
                              status,egress_policy,created_at,updated_at,provenance)
  select r.owner_id,r.id,r.kind,t.family_id,r.revision,r.prev_id,
    not exists(select from records c where (c.owner_id,c.prev_id)=(r.owner_id,r.id)),
    v->>'status',v->>'egress_policy',(v->>'created_at')::timestamptz,
    (v->>'updated_at')::timestamptz,nullif(v->'provenance','null')
  from records r join tree t using(owner_id,kind,id)
  where r.fixed_family is null or t.family_id=r.fixed_family;
  get diagnostics written=row_count;
  if written<>expected then raise check_violation using message='unresolved or stale version family'; end if;

  insert into record_shapes(owner_id,id,kind,element_id,labels,outer_keys,payload_keys,
                            outer_revision,null_node_type,created_text,updated_text,command_fingerprint,search_text)
  select owner_id,id,kind,element_id,labels,array(select jsonb_object_keys(p)),
    array(select jsonb_object_keys(v)),(p->>'revision')::int,
    coalesce(p->'node_type'='null'::jsonb,false),v->>'created_at',v->>'updated_at',p->>'command_fingerprint',p->>'search_text'
  from jsonb_to_recordset(batch) as n(owner_id text,id text,kind text,element_id text,labels text[],p jsonb,v jsonb)
  where kind not like 'FounderGraph%';
end $$;
revoke all on function prepare_nodes(jsonb), load_ledger(jsonb)
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
commit;
