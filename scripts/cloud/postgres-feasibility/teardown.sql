-- Remove only the marked spike. No CASCADE: outside dependencies abort removal.
begin;
do $$
begin
  if (select obj_description(oid,'pg_namespace') from pg_namespace
      where nspname='nebula_feasibility') is distinct from
      'Nebula M-0 synthetic-only feasibility spike' then
    raise exception 'synthetic schema marker missing';
  end if;
end;
$$;
drop view nebula_feasibility.visible_relations;
drop function nebula_feasibility.write_node(uuid,text,text,text,boolean,integer,text);
drop table nebula_feasibility.relations;
drop table nebula_feasibility.receipts;
alter table nebula_feasibility.nodes drop constraint current_version_exists;
drop table nebula_feasibility.versions;
drop table nebula_feasibility.nodes;
drop schema nebula_feasibility;
commit;
