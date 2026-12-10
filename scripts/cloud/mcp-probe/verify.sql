-- All writes in this permission test are rolled back.
begin;
set local role nebula_mcp_probe;
do $$
declare
  owner constant uuid := '00000000-0000-4000-8000-000000000011';
  n integer;
  target record;
begin
  if (select count(*) from nebula_feasibility.nodes where owner_id<>owner)<>0 then
    raise exception 'owner isolation failed'; end if;
  n := nebula_feasibility.write_node(owner,'mcp-probe-SQL-VERIFY','Source',
    'synthetic verification',true,0,'mcp-probe-SQL-VERIFY');
  if n<>1 then raise exception 'initial revision'; end if;
  n := nebula_feasibility.write_node(owner,'mcp-probe-SQL-VERIFY','Source',
    'synthetic verification',true,0,'mcp-probe-SQL-VERIFY');
  if n<>1 or (select count(*) from nebula_feasibility.versions
    where owner_id=owner and node_id='mcp-probe-SQL-VERIFY')<>1 then
    raise exception 'retry duplicated'; end if;
  if (select markdown from nebula_feasibility.versions
    where owner_id=owner and node_id='mcp-probe-SQL-VERIFY')<>'synthetic verification' then
    raise exception 'readback mismatch'; end if;
  begin
    perform nebula_feasibility.write_node('00000000-0000-4000-8000-000000000001',
      'mcp-probe-SQL-DENIED','Source','synthetic',true,0,'mcp-probe-SQL-DENIED');
    raise exception 'other owner accepted';
  exception when insufficient_privilege then null; end;
  begin
    perform nebula_feasibility.write_node(owner,'not-probe','Source','synthetic',true,0,'not-probe');
    raise exception 'other prefix accepted';
  exception when insufficient_privilege then null; end;
  begin
    delete from nebula_feasibility.nodes where id='mcp-probe-SQL-VERIFY';
    raise exception 'delete accepted';
  exception when insufficient_privilege then null; end;
  for target in select tablename from pg_catalog.pg_tables where schemaname='public' loop
    if pg_catalog.has_table_privilege(current_user,format('public.%I',target.tablename),'SELECT')
      or pg_catalog.has_table_privilege(current_user,format('public.%I',target.tablename),'INSERT') then
      raise exception 'existing application privilege'; end if;
  end loop;
  if pg_catalog.has_table_privilege(current_user,'nebula_feasibility.relations','SELECT')
    or pg_catalog.has_table_privilege(current_user,'nebula_feasibility.search_documents','SELECT') then
    raise exception 'unrelated probe access'; end if;
  if pg_catalog.has_schema_privilege('anon','nebula_feasibility','USAGE')
    or pg_catalog.has_schema_privilege('authenticated','nebula_feasibility','USAGE') then
    raise exception 'data API exposure'; end if;
end;
$$;
set constraints all immediate;
rollback;
