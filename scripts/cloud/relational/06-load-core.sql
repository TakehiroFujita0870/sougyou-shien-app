-- Private import of Ideas, Assets and Briefs. Section layout retains original order and key presence.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;
create table core_section_shapes (
  owner_id text not null, report_id text not null, position integer not null check(position>=0),
  section_no integer not null, keys text[] not null, null_keys text[] not null,
  primary key(owner_id,report_id,position), unique(owner_id,report_id,section_no),
  foreign key(owner_id,report_id,section_no) references report_sections(owner_id,report_id,section_no)
);
create table core_body_nulls (
  owner_id text not null, id text not null, kind text not null, null_keys text[] not null,
  primary key(owner_id,id), foreign key(owner_id,kind,id) references record_versions(owner_id,kind,id)
);
select seal_version_table('core_section_shapes');
select seal_version_table('core_body_nulls');
create function load_core(batch jsonb) returns void language plpgsql
set search_path=pg_catalog,nebula_graph,pg_temp as $$
declare n record; x jsonb; s jsonb; sec jsonb; pos bigint; num integer; allowed text[];
  common text[]:=array['id','owner_id','egress_policy','revision','supersedes_id',
                       'created_at','updated_at','provenance','status'];
  fields text[]:=array['index','content','facts','owner_decisions','inferences','unconfirmed','claim_ids','evidence_ids'];
  legacy integer; family text;
begin
  if jsonb_typeof(batch) is distinct from 'array' then
    raise invalid_parameter_value using message='invalid core batch'; end if;
  for n in
    select * from jsonb_to_recordset(batch) as n(owner_id text,id text,kind text,p jsonb,v jsonb,labels jsonb)
    where kind in ('idea','asset','person','idea_brief_version')
    order by array_position(array['idea','asset','person','idea_brief_version'],kind)
  loop
    x:=n.v;
    if jsonb_typeof(x) is distinct from 'object'
      or x->>'id' is distinct from n.id or x->>'owner_id' is distinct from n.owner_id
      or n.p->>'id' is distinct from n.id or n.p->>'owner_id' is distinct from n.owner_id
      or (n.p->>'node_type' is distinct from n.kind and
          (n.kind<>'idea_brief_version' or n.p->>'node_type' is not null
           or (n.labels @> '["IdeaBriefVersion"]'::jsonb) is not true))
    then raise invalid_parameter_value using message='core identity mismatch'; end if;
    allowed:=common || case n.kind
      when 'idea' then array['title','summary','description','source_text','tags']
      when 'asset' then array['name','kind','home_category','description','details']
      when 'person' then array['name','kind','home_category','description','details','contact','private_notes']
      when 'idea_brief_version' then array['idea_lineage_root_id','based_on_idea_id','origin','change_reason',
        'report_markdown','research_run_ids','sections'] end;
    if exists(select from jsonb_object_keys(x) k where not k=any(allowed)) then
      raise invalid_parameter_value using message='unknown core field'; end if;
    if exists(select from jsonb_each(x) where not key=any(common) and value<>'null'::jsonb
      and case when key in ('tags','sections','research_run_ids') then jsonb_typeof(value)<>'array'
        when key in ('details','contact') then jsonb_typeof(value)<>'object'
        else jsonb_typeof(value)<>'string' end)
      or exists(select from jsonb_array_elements(coalesce(nullif(x->'tags','null'::jsonb),'[]'::jsonb)) e
                where jsonb_typeof(e)<>'string')
      or exists(select from jsonb_array_elements(coalesce(nullif(x->'research_run_ids','null'::jsonb),'[]'::jsonb)) e
                where jsonb_typeof(e)<>'string')
    then raise invalid_parameter_value using message='invalid core value type'; end if;
    insert into core_body_nulls values(n.owner_id,n.id,n.kind,
      array(select key from jsonb_each(x) where value='null'::jsonb and not key=any(common)));
    case n.kind
    when 'idea' then
      if x ? 'tags' and jsonb_typeof(x->'tags') is distinct from 'array' then
        raise invalid_parameter_value using message='invalid tags'; end if;
      insert into ideas(owner_id,id,title,summary,description,source_text,tags)
      values(n.owner_id,n.id,x->>'title',coalesce(x->>'summary',''),coalesce(x->>'description',''),
        coalesce(x->>'source_text',''),array(select jsonb_array_elements_text(coalesce(x->'tags','[]'::jsonb))));
    when 'asset','person' then
      if (n.kind='person' and x->>'kind' is distinct from 'person')
        or (n.kind='asset' and (x->>'kind' is null or x->>'kind' not in
          ('strength','knowledge','experience','artifact','data','equipment','channel','organization','barrier')
          and not coalesce(x->>'kind'='capability' and (n.p->>'revision')::integer in (0,1)
                   and x->>'supersedes_id' is null,false)))
      then raise invalid_parameter_value using message='invalid asset kind'; end if;
      legacy:=null;
      if (n.p->>'revision')::integer=0 and exists(select from record_versions
        where owner_id=n.owner_id and id=n.id and revision=1) then legacy:=0;
      elsif not x ? 'revision' and (n.p->>'revision')::integer=1 then legacy:=1; end if;
      insert into assets(owner_id,id,kind,name,asset_kind,home_category,description,details,contact,private_notes,legacy_revision)
      values(n.owner_id,n.id,n.kind,x->>'name',x->>'kind',x->>'home_category',coalesce(x->>'description',''),
        coalesce(nullif(x->'details','null'::jsonb),'{}'::jsonb),nullif(x->'contact','null'::jsonb),
        x->>'private_notes',legacy);
    when 'idea_brief_version' then
      select family_id into family from record_versions where owner_id=n.owner_id and id=n.id
        and kind=n.kind;
      if family is null or x->>'idea_lineage_root_id' is distinct from family then
        raise invalid_parameter_value using message='invalid brief lineage'; end if;
      insert into reports(owner_id,id,idea_version_id,origin,change_reason,markdown,research_run_ids)
      values(n.owner_id,n.id,x->>'based_on_idea_id',x->>'origin',x->>'change_reason',x->>'report_markdown',
        array(select jsonb_array_elements_text(coalesce(nullif(x->'research_run_ids','null'::jsonb),'[]'::jsonb))));
      s:=coalesce(nullif(x->'sections','null'::jsonb),'[]'::jsonb);
      if jsonb_typeof(s) is distinct from 'array' then
        raise invalid_parameter_value using message='invalid sections'; end if;
      for sec,pos in select value,ordinality-1 from jsonb_array_elements(s) with ordinality loop
        if jsonb_typeof(sec) is distinct from 'object' or jsonb_typeof(sec->'index') is distinct from 'number'
          or exists(select from jsonb_object_keys(sec) k where not k=any(fields))
        then raise invalid_parameter_value using message='invalid section shape'; end if;
        num:=(sec->>'index')::integer;
        if num not between 0 and 7 or exists(select from jsonb_each(sec) where key='content'
          and jsonb_typeof(value) not in ('string','null'))
          or exists(select from jsonb_each(sec) where key not in ('index','content')
            and jsonb_typeof(value) not in ('array','null'))
        then raise invalid_parameter_value using message='invalid section value'; end if;
        if exists(select from jsonb_each(sec) f cross join lateral
          jsonb_array_elements(case when jsonb_typeof(f.value)='array' then f.value else '[]'::jsonb end) e
          where jsonb_typeof(e)<>'string')
        then raise invalid_parameter_value using message='invalid section list'; end if;
        insert into report_sections(owner_id,report_id,section_no,content,facts,owner_decisions,ai_inferences,unconfirmed)
          values(n.owner_id,n.id,num,coalesce(sec->>'content',''),
          array(select jsonb_array_elements_text(coalesce(nullif(sec->'facts','null'::jsonb),'[]'::jsonb))),
          array(select jsonb_array_elements_text(coalesce(nullif(sec->'owner_decisions','null'::jsonb),'[]'::jsonb))),
          array(select jsonb_array_elements_text(coalesce(nullif(sec->'inferences','null'::jsonb),'[]'::jsonb))),
          array(select jsonb_array_elements_text(coalesce(nullif(sec->'unconfirmed','null'::jsonb),'[]'::jsonb))));
        insert into core_section_shapes values(n.owner_id,n.id,pos,num,
          array(select jsonb_object_keys(sec)),array(select key from jsonb_each(sec) where value='null'::jsonb));
        insert into section_claims(owner_id,report_id,section_no,position,claim_id)
          select n.owner_id,n.id,num,ordinality-1,value from jsonb_array_elements_text(
            coalesce(nullif(sec->'claim_ids','null'::jsonb),'[]'::jsonb)) with ordinality;
        insert into section_evidence(owner_id,report_id,section_no,position,evidence_id)
          select n.owner_id,n.id,num,ordinality-1,value from jsonb_array_elements_text(
            coalesce(nullif(sec->'evidence_ids','null'::jsonb),'[]'::jsonb)) with ordinality;
      end loop;
      insert into report_sections(owner_id,report_id,section_no)
        select n.owner_id,n.id,i from generate_series(0,7) i where not exists(
          select from core_section_shapes sh where sh.owner_id=n.owner_id and sh.report_id=n.id and sh.section_no=i);
    end case;
  end loop;
end $$;
create trigger initial_section_shape before insert on core_section_shapes
  for each row execute function nebula_graph.check_section_insert();
create view core_raw_payloads with (security_invoker=true) as
  select owner_id,id,kind,jsonb_build_object('title',title,'summary',summary,'description',description,
    'source_text',source_text,'tags',tags) body from ideas
  union all
  select owner_id,id,kind,jsonb_build_object('name',name,'kind',asset_kind,'home_category',home_category,
    'description',description,'details',details,'contact',contact,'private_notes',private_notes) from assets
  union all
  select r.owner_id,r.id,r.kind,jsonb_build_object('idea_lineage_root_id',v.family_id,
    'based_on_idea_id',r.idea_version_id,'origin',r.origin,'change_reason',r.change_reason,
    'report_markdown',r.markdown,'research_run_ids',r.research_run_ids,
    'sections',coalesce((
      select jsonb_agg((
        select coalesce(jsonb_object_agg(k,case when k=any(sh.null_keys) then 'null'::jsonb else b.body->k end),'{}'::jsonb)
        from unnest(sh.keys) k
      ) order by sh.position)
      from core_section_shapes sh join report_sections s on
        (s.owner_id,s.report_id,s.section_no)=(sh.owner_id,sh.report_id,sh.section_no)
      cross join lateral (select jsonb_build_object('index',s.section_no,'content',s.content,
        'facts',s.facts,'owner_decisions',s.owner_decisions,'inferences',s.ai_inferences,
        'unconfirmed',s.unconfirmed,
        'claim_ids',coalesce((select jsonb_agg(c.claim_id order by c.position) from section_claims c
          where (c.owner_id,c.report_id,c.section_no)=(s.owner_id,s.report_id,s.section_no)),'[]'::jsonb),
        'evidence_ids',coalesce((select jsonb_agg(e.evidence_id order by e.position) from section_evidence e
          where (e.owner_id,e.report_id,e.section_no)=(s.owner_id,s.report_id,s.section_no)),'[]'::jsonb)
      )) b(body)
      where sh.owner_id=r.owner_id and sh.report_id=r.id
    ),'[]'::jsonb)) from reports r join record_versions v using(owner_id,id);
create view core_payloads with (security_invoker=true) as
  select p.owner_id,p.id,p.kind,p.body || coalesce((
    select jsonb_object_agg(k,'null'::jsonb) from unnest(n.null_keys) k
  ),'{}'::jsonb) body from core_raw_payloads p left join core_body_nulls n using(owner_id,id,kind);
revoke all on core_payloads,core_raw_payloads from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
revoke all on function load_core(jsonb) from public,anon,authenticated,service_role,
  nebula_graph_reader,nebula_graph_writer;
commit;
