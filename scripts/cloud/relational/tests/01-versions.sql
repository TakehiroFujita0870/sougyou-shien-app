-- All data here is synthetic. Test the final state of each attempted change.
create function pg_temp.reject(stmt text, expected text) returns void language plpgsql as $$
begin
  execute stmt;
  set constraints all immediate;
  raise exception 'unexpected acceptance: %', stmt;
exception when others then
  if sqlstate <> expected then raise; end if;
end $$;

insert into record_versions(owner_id,id,kind,family_id,revision,prev_id,status,is_head,created_at)
values ('owner-mvp','idea-0','idea','idea-0',0,null,'draft',true,now()),
       ('other','other-0','idea','other-0',0,null,'draft',true,now()),
       ('owner-mvp','asset-a','asset','asset-a',1,null,'active',false,now()),
       ('owner-mvp','asset-b','asset','asset-a',2,'asset-a','active',false,now()),
       ('owner-mvp','asset-c','asset','asset-a',3,'asset-b','archived',true,now()),
       ('owner-mvp','report-1','idea_brief_version','idea-0',1,null,null,true,now());
insert into ideas(owner_id,id,title) values
  ('owner-mvp','idea-0','下書き'), ('other','other-0','別の案');
insert into assets(owner_id,id,asset_kind,name,home_category,legacy_revision) values
  ('owner-mvp','asset-a','knowledge','初版',null,0),
  ('owner-mvp','asset-b','knowledge','初版','criterion',null),
  ('owner-mvp','asset-c','knowledge','初版','criterion',null);
insert into reports(owner_id,id,idea_version_id,change_reason)
  values ('owner-mvp','report-1','idea-0','initial');
insert into report_sections(owner_id,report_id,section_no,content)
  select 'owner-mvp','report-1',n,case when n=0 then '元の本文' else '' end
  from generate_series(0,7) n;

set constraints all immediate;
set constraints all deferred;
select pg_temp.reject($q$update record_versions set is_head=false where id='asset-c'$q$,'23514');
select pg_temp.reject($q$update ideas set title='別の本文'$q$,'23514');
select pg_temp.reject($q$delete from report_sections where section_no=7$q$,'23514');
select pg_temp.reject($q$insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
  values ('owner-mvp','bad','idea','bad',0,'draft',now())$q$,'23514');
select pg_temp.reject($q$insert into assets(owner_id,id,name,asset_kind)
  values ('owner-mvp','idea-0','他種別','knowledge')$q$,'23503');
select pg_temp.reject($q$
  insert into record_versions(owner_id,id,kind,family_id,revision,created_at)
    values ('owner-mvp','bad','idea_brief_version','other-0',1,now());
  insert into reports(owner_id,id,idea_version_id,change_reason)
    values ('owner-mvp','bad','other-0','initial')$q$,'23503');
select pg_temp.reject($q$
  insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at,egress_policy)
    values ('owner-mvp','private','person','private',1,'active',now(),'shareable');
  insert into assets(owner_id,id,name,kind,asset_kind,private_notes)
    values ('owner-mvp','private','合成','person','person','private')$q$,'23514');
select pg_temp.reject($q$
  update record_versions set is_head=false where id='asset-c';
  insert into record_versions(owner_id,id,kind,family_id,revision,prev_id,status,created_at)
    values ('owner-mvp','gap','asset','asset-a',5,'asset-c','active',now());
  insert into assets(owner_id,id,name,asset_kind) values ('owner-mvp','gap','飛び版','knowledge')$q$,'23514');
select pg_temp.reject($q$insert into record_versions(owner_id,id,kind,family_id,revision,prev_id,status,created_at)
  values ('owner-mvp','branch','asset','asset-a',2,'asset-a','active',now())$q$,'23505');
select pg_temp.reject($q$insert into record_versions(owner_id,id,kind,family_id,revision,prev_id,status,is_head,created_at)
  values ('owner-mvp','cycle','asset','asset-a',5,'cycle','active',false,now())$q$,'23514');

do $$
begin
  if exists (select from record_versions where kind='asset' and is_head and status='active')
    or not exists (select from assets where id='asset-a' and legacy_revision=0 and home_category is null)
    or (select content from report_sections where section_no=0) <> '元の本文'
  then raise exception 'legacy or archive mismatch'; end if;
  if exists (select from pg_class t cross join pg_roles r
    where t.relnamespace='nebula_graph'::regnamespace and t.relkind='r'
      and r.rolname in ('anon','authenticated','service_role','nebula_graph_reader','nebula_graph_writer')
      and (not t.relrowsecurity or has_table_privilege(r.oid,t.oid,'select,insert,update,delete')))
  then raise exception 'unexpected early access'; end if;
end $$;

update record_versions set is_head=false where id='asset-c' and is_head;
insert into record_versions(owner_id,id,kind,family_id,revision,prev_id,status,created_at)
  values ('owner-mvp','asset-d','asset','asset-a',4,'asset-c','active',now());
insert into assets(owner_id,id,name,asset_kind,home_category)
  values ('owner-mvp','asset-d','初版','knowledge','criterion');
set constraints all immediate;
do $$
begin
  if (select count(*) from record_versions v join assets a using(owner_id,id)
      where v.is_head and v.status='active' and a.home_category='criterion'
        and v.owner_id='owner-mvp' and v.family_id='asset-a' and v.revision=4) <> 1
  then raise exception 'restore mismatch'; end if;
end $$;
set constraints all deferred;
