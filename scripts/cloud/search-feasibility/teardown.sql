-- No CASCADE: retain everything if another app has begun using these objects.
begin;
do $$ begin
  if (select obj_description(oid,'pg_namespace') from pg_namespace
      where nspname='nebula_search_extensions') is distinct from
      'Nebula M-0 synthetic Japanese search spike' then
    raise exception 'Japanese search spike marker missing';
  end if;
end; $$;
drop function nebula_feasibility.search_candidates(uuid,text,nebula_search_extensions.vector);
drop table nebula_feasibility.search_documents;
drop extension pgroonga;
drop extension vector;
drop schema nebula_search_extensions;
commit;
