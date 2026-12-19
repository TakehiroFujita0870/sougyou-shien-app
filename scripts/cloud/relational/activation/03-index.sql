-- The existing index queue and cache generation remain the sole owners of
-- search eligibility and invalidation. Nothing is enqueued by a shadow import.
begin;
set local search_path=nebula_graph,pg_catalog,pg_temp;
create trigger index_new_record after insert on write_journal for each row
  when (new.operation in ('node','snapshot'))
  execute function enqueue_search_index_record();
create trigger invalidate_new_record after insert on write_journal
  for each statement execute function bump_search_source_generation();
commit;
