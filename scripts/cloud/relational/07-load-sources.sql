-- Private import and inverse projection. The ledger is supplied by the caller.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;
create table source_load_shapes (
  owner_id text not null, id text not null, kind text not null,
  keys text[] not null, extra jsonb not null,
  primary key(owner_id,id),
  foreign key(owner_id,kind,id) references record_versions(owner_id,kind,id)
);
select seal_version_table('source_load_shapes');
create function load_sources(batch jsonb) returns void language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp as $$
declare n record; allowed text[]; common text[] := array['id','owner_id','egress_policy',
  'revision','supersedes_id','created_at','updated_at','provenance','status'];
  x jsonb; chunk text; quoted boolean;
begin
  if jsonb_typeof(batch) is distinct from 'array' then
    raise invalid_parameter_value using message='invalid source batch'; end if;
  for n in
    select * from jsonb_to_recordset(batch) as n(owner_id text,id text,kind text,p jsonb,v jsonb)
    where kind in ('source','source_revision','content_chunk','claim','evidence','facet')
    order by array_position(array['source','source_revision','content_chunk','claim','evidence','facet'],kind)
  loop
    x:=n.v;
    if jsonb_typeof(x) is distinct from 'object'
      or x->>'id' is distinct from n.id or x->>'owner_id' is distinct from n.owner_id
      or n.p->>'id' is distinct from n.id or n.p->>'owner_id' is distinct from n.owner_id
      or n.p->>'node_type' is distinct from n.kind
    then raise invalid_parameter_value using message='source identity mismatch'; end if;
    allowed:=common || case n.kind
      when 'source' then array['title','kind','locator','current_revision_id']
      when 'source_revision' then array['source_id','content','locator','content_hash','retrieved_at']
      when 'content_chunk' then array['source_revision_id','ordinal','char_start','char_end','text',
        'content_locator','text_hash','provenance_id']
      when 'claim' then array['text','claim_type','classification','confidence','evidence_ids']
      when 'evidence' then array['claim_id','source_revision_id','content_chunk_id','chunk_id',
        'material_id','excerpt','locator','polarity','confidence','content_hash','char_start','char_end']
      when 'facet' then array['namespace','value','normalized_value','provenance_id'] end;
    if exists(select from jsonb_object_keys(x) k where not k=any(allowed)) then
      raise invalid_parameter_value using message='unknown source payload field'; end if;
    if exists(select from jsonb_each(x) where not key=any(common) and value<>'null'::jsonb
      and case when key='evidence_ids' then jsonb_typeof(value)<>'array'
        when key in ('ordinal','char_start','char_end','confidence') then jsonb_typeof(value)<>'number'
        else jsonb_typeof(value)<>'string' end)
      or (jsonb_typeof(x->'evidence_ids')='array' and exists(
        select from jsonb_array_elements(x->'evidence_ids') a where jsonb_typeof(a)<>'string'))
    then raise invalid_parameter_value using message='invalid source payload type'; end if;
    if n.kind='evidence' and x->>'content_chunk_id' is not null and x->>'chunk_id' is not null then
      raise invalid_parameter_value using message='ambiguous chunk reference'; end if;
    insert into source_load_shapes values(n.owner_id,n.id,n.kind,
      array(select jsonb_object_keys(x)),coalesce((
        select jsonb_object_agg(key,value) from jsonb_each(x)
        where not key=any(common) and (value='null'::jsonb
          or key in ('provenance_id','retrieved_at','content_locator'))
      ),'{}'::jsonb));
    case n.kind
      when 'source' then
        insert into sources(owner_id,id,title,source_kind,locator,current_version_id)
        values(n.owner_id,n.id,x->>'title',x->>'kind',x->>'locator',x->>'current_revision_id');
      when 'source_revision' then
        insert into source_versions(owner_id,id,source_id,locator,retrieved_at,content,content_hash)
        values(n.owner_id,n.id,x->>'source_id',x->>'locator',(x->>'retrieved_at')::timestamptz,
          x->>'content',x->>'content_hash');
      when 'content_chunk' then
        insert into passages(owner_id,id,source_version_id,ordinal,start_pos,end_pos,text_hash,excerpt_or_locator,is_locator)
        values(n.owner_id,n.id,x->>'source_revision_id',(x->>'ordinal')::integer,
          (x->>'char_start')::integer,(x->>'char_end')::integer,x->>'text_hash',
          coalesce(nullif(x->>'text',''),x->>'content_locator'),coalesce(x->>'text','')='');
      when 'claim' then
        insert into claims(owner_id,id,text,claim_type,classification,confidence,legacy_evidence_ids)
        values(n.owner_id,n.id,x->>'text',x->>'claim_type',x->>'classification',(x->>'confidence')::numeric,
          case when jsonb_typeof(x->'evidence_ids')='array'
            then array(select jsonb_array_elements_text(x->'evidence_ids')) end);
      when 'evidence' then
        chunk:=coalesce(x->>'content_chunk_id',x->>'chunk_id');
        quoted:=(x->>'char_start') is not null or (x->>'char_end') is not null;
        insert into evidence(owner_id,id,claim_id,source_version_id,passage_id,material_id,
          legacy_chunk_id,legacy_excerpt,start_pos,end_pos,content_hash,locator,polarity,confidence)
        values(n.owner_id,n.id,x->>'claim_id',x->>'source_revision_id',
          case when quoted then chunk end,x->>'material_id',case when not quoted then chunk end,
          nullif(x->>'excerpt',''),(x->>'char_start')::integer,(x->>'char_end')::integer,
          x->>'content_hash',x->>'locator',x->>'polarity',(x->>'confidence')::numeric);
      when 'facet' then
        insert into facets(owner_id,id,namespace,value,normalized_value)
        values(n.owner_id,n.id,x->>'namespace',x->>'value',x->>'normalized_value');
    end case;
  end loop;
end $$;

create view source_payloads with (security_invoker=true) as
with bodies as (
  select owner_id,id,kind,jsonb_build_object('title',title,'kind',source_kind,'locator',locator,
    'current_revision_id',current_version_id) body from sources
  union all
  select owner_id,id,kind,jsonb_build_object('source_id',source_id,'content',content,
    'content_hash',content_hash,'locator',locator,'retrieved_at',retrieved_at) from source_versions
  union all
  select owner_id,id,kind,jsonb_build_object('source_revision_id',source_version_id,'ordinal',ordinal,
    'char_start',start_pos,'char_end',end_pos,'text_hash',text_hash,
    'text',case when is_locator then '' else excerpt_or_locator end,
    'content_locator',case when is_locator then excerpt_or_locator end) from passages
  union all
  select owner_id,id,kind,jsonb_build_object('text',text,'claim_type',claim_type,
    'classification',classification,'confidence',confidence,'evidence_ids',legacy_evidence_ids) from claims
  union all
  select owner_id,id,kind,jsonb_build_object('claim_id',claim_id,'source_revision_id',source_version_id,
    'content_chunk_id',coalesce(passage_id,legacy_chunk_id),'chunk_id',legacy_chunk_id,
    'material_id',material_id,'excerpt',coalesce(legacy_excerpt,''),'locator',locator,
    'polarity',polarity,'confidence',confidence,'content_hash',content_hash,
    'char_start',start_pos,'char_end',end_pos) from evidence
  union all
  select owner_id,id,kind,jsonb_build_object('namespace',namespace,'value',value,
    'normalized_value',normalized_value) from facets
)
select b.owner_id,b.id,b.kind,coalesce((
  select jsonb_object_agg(k,case when s.extra ? k then s.extra->k else b.body->k end)
  from unnest(s.keys) k where b.body ? k or s.extra ? k
),'{}'::jsonb) body
from bodies b join source_load_shapes s using(owner_id,id,kind);
revoke all on source_payloads from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
revoke all on function load_sources(jsonb) from public,anon,authenticated,service_role,
  nebula_graph_reader,nebula_graph_writer;
commit;
