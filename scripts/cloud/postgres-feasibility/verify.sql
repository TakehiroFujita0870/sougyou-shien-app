-- Repeatable assertions; successful execution rolls back all test mutations.
begin;
do $$
declare
  owner_a constant uuid := '00000000-0000-4000-8000-000000000001';
  owner_b constant uuid := '00000000-0000-4000-8000-000000000002';
  body text;
  n integer;
  api_role text;
begin
  select markdown into body from nebula_feasibility.versions
    where owner_id=owner_a and node_id='idea' and revision=1;
  if body is null or position('[架空出典](https://example.com/nebula-feasibility)' in body)=0
     or position('```mermaid' in body)=0 then raise exception 'persistence failed'; end if;
  if (select count(*) from nebula_feasibility.receipts where owner_id in (owner_a,owner_b))<>7
     or (select count(*) from nebula_feasibility.versions where owner_id in (owner_a,owner_b))<>7 then
    raise exception 'retry duplicated data'; end if;
  begin
    perform nebula_feasibility.write_node(owner_a,'idea','Idea','wrong',true,0,'stale');
    raise exception 'stale update accepted';
  exception when serialization_failure then null; end;
  begin
    perform nebula_feasibility.write_node(owner_a,'idea','Idea','wrong',true,0,'idea-1');
    raise exception 'request key collision accepted';
  exception when invalid_parameter_value then null; end;
  begin
    insert into nebula_feasibility.relations
      (owner_id,id,source_id,target_id,predicate,basis_node_id,basis_revision,quote)
      values (owner_a,'cross-owner','idea','other','REUSES','idea',1,'日本酒');
    raise exception 'cross-owner relation accepted';
  exception when foreign_key_violation then null; end;
  begin
    insert into nebula_feasibility.relations
      select owner_id,'duplicate',source_id,target_id,predicate,basis_node_id,basis_revision,
        quote,active,shareable,expires_at from nebula_feasibility.relations where id='valid';
    raise exception 'duplicate relation accepted';
  exception when unique_violation then null; end;
  if (select count(*) from nebula_feasibility.visible_relations where owner_id=owner_a)<>4
     or (select count(*) from nebula_feasibility.visible_relations where owner_id=owner_b)<>1 then
    raise exception 'visibility projection failed'; end if;
  update nebula_feasibility.relations set shareable=false where owner_id=owner_a and id='valid';
  if (select count(*) from nebula_feasibility.visible_relations where owner_id=owner_a)<>3 then
    raise exception 'relation privacy failed'; end if;
  update nebula_feasibility.relations set shareable=true where owner_id=owner_a and id='valid';
  update nebula_feasibility.nodes set shareable=false where owner_id=owner_a and id='source';
  if (select count(*) from nebula_feasibility.visible_relations where owner_id=owner_a)<>2 then
    raise exception 'source privacy failed'; end if;
  update nebula_feasibility.nodes set shareable=true where owner_id=owner_a and id='source';
  update nebula_feasibility.nodes set deleted=true where owner_id=owner_a and id='source';
  if (select count(*) from nebula_feasibility.visible_relations where owner_id=owner_a)<>2 then
    raise exception 'source deletion failed'; end if;
  update nebula_feasibility.nodes set deleted=false where owner_id=owner_a and id='source';
  update nebula_feasibility.nodes set deleted=true where owner_id=owner_a and id='idea';
  if exists(select 1 from nebula_feasibility.visible_relations where owner_id=owner_a) then
    raise exception 'evidence deletion failed'; end if;
  update nebula_feasibility.nodes set deleted=false where owner_id=owner_a and id='idea';
  with recursive walk(id,path,depth) as (
    select 'idea'::text, array['idea']::text[], 0
    union all
    select r.target_id, w.path||r.target_id, w.depth+1
    from walk w join nebula_feasibility.visible_relations r
      on r.owner_id=owner_a and r.source_id=w.id
    where w.depth<2 and not r.target_id=any(w.path)
  ) select count(*) into n from walk;
  if n<>3 then raise exception 'bounded traversal failed'; end if;
  update nebula_feasibility.nodes set deleted=true where owner_id=owner_a and id='criterion';
  if (select count(*) from nebula_feasibility.visible_relations where owner_id=owner_a)<>1 then
    raise exception 'soft deletion failed'; end if;
  update nebula_feasibility.nodes set deleted=false where owner_id=owner_a and id='criterion';
  if (select count(*) from nebula_feasibility.visible_relations where owner_id=owner_a)<>4 then
    raise exception 'restoration failed'; end if;
  if nebula_feasibility.write_node(owner_a,'idea','Idea',body||E'\n改訂',true,1,'idea-2')<>2
     or nebula_feasibility.write_node(owner_a,'idea','Idea',body||E'\n改訂',true,1,'idea-2')<>2 then
    raise exception 'revision retry failed'; end if;
  if (select count(*) from nebula_feasibility.versions where owner_id=owner_a and node_id='idea')<>2
     or exists(select 1 from nebula_feasibility.visible_relations where owner_id=owner_a) then
    raise exception 'history or stale evidence failed'; end if;
  if exists(select 1 from pg_class c join pg_namespace s on s.oid=c.relnamespace
    where s.nspname='nebula_feasibility' and c.relkind='r' and not c.relrowsecurity) then
    raise exception 'RLS missing'; end if;
  if has_schema_privilege('anon','nebula_feasibility','USAGE')
     or has_schema_privilege('authenticated','nebula_feasibility','USAGE')
     or has_function_privilege('anon',
       'nebula_feasibility.write_node(uuid,text,text,text,boolean,integer,text)','EXECUTE') then
    raise exception 'unexpected API access'; end if;
  foreach api_role in array array['anon','authenticated'] loop
    if has_function_privilege(api_role,
       'nebula_feasibility.write_node(uuid,text,text,text,boolean,integer,text)','EXECUTE')
       or has_table_privilege(api_role,'nebula_feasibility.nodes','SELECT') then
      raise exception 'unexpected table/function grant'; end if;
    begin
      execute pg_catalog.format('set local role %I',api_role);
      execute 'select count(*) from nebula_feasibility.nodes';
      raise exception 'API role read was accepted';
    exception when insufficient_privilege then null; end;
  end loop;
  set constraints all immediate;
end;
$$;
select 'persistence_revision_retry_projection_traversal_acl_pass' as status;
rollback;
