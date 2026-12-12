-- Resumable, owner-only index work. Apply after graph-search.sql.
begin;

create table nebula_graph.search_index_queue (
  owner_id text not null check (owner_id = 'owner-mvp'),
  node_id text not null check (length(node_id) between 1 and 200),
  status text not null default 'pending' check (status in ('pending','leased','failed')),
  attempts smallint not null default 0 check (attempts between 0 and 5),
  next_attempt_at timestamptz not null default clock_timestamp(),
  lease_token text,
  lease_until timestamptz,
  last_error_code text check (last_error_code is null or last_error_code in (
    'ai_unavailable','database_unavailable','invalid_embedding','invalid_index_document',
    'lease_expired','source_changed'
  )),
  updated_at timestamptz not null default clock_timestamp(),
  primary key (owner_id,node_id),
  check ((status='leased') = (lease_token is not null and lease_until is not null))
);
create index search_index_queue_pending
  on nebula_graph.search_index_queue(next_attempt_at,node_id)
  where status='pending';
create index search_index_queue_leased
  on nebula_graph.search_index_queue(lease_until,node_id)
  where status='leased';

alter table nebula_graph.search_index_queue enable row level security;
create policy graph_search_index_queue_writer on nebula_graph.search_index_queue
  for all to nebula_graph_writer
  using(owner_id='owner-mvp') with check(owner_id='owner-mvp');
create policy graph_search_documents_writer on nebula_graph.search_documents
  for all to nebula_graph_writer
  using(owner_id='owner-mvp' and egress_policy='shareable' and is_current and not deleted)
  with check(owner_id='owner-mvp' and egress_policy='shareable' and is_current and not deleted);

revoke all on table nebula_graph.search_index_queue
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
revoke all on table nebula_graph.search_documents
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
grant select,insert,update,delete on nebula_graph.search_index_queue to nebula_graph_writer;
grant select,insert,update,delete on nebula_graph.search_documents to nebula_graph_writer;
grant select on nebula_graph.search_documents to nebula_graph_reader;
grant usage on schema nebula_search_extensions to nebula_graph_writer,nebula_graph_reader;
grant execute on function nebula_graph.search_candidates(text,text,nebula_search_extensions.vector)
  to nebula_graph_reader;

create function nebula_graph.enqueue_search_index_target(p_owner text, p_node_id text)
returns void
language plpgsql security invoker set search_path = '' as $function$
begin
  if p_owner is distinct from 'owner-mvp' or p_node_id is null
     or length(p_node_id) < 1 or length(p_node_id) > 200 then
    return;
  end if;
  insert into nebula_graph.search_index_queue(owner_id,node_id,status,attempts,next_attempt_at,
      lease_token,lease_until,last_error_code,updated_at)
  values ('owner-mvp',p_node_id,'pending',0,clock_timestamp(),null,null,null,clock_timestamp())
  on conflict (owner_id,node_id) do update set
    status='pending', attempts=0, next_attempt_at=clock_timestamp(),
    lease_token=null, lease_until=null, last_error_code=null, updated_at=clock_timestamp();
end;
$function$;

create function nebula_graph.enqueue_search_index_record()
returns trigger
language plpgsql security invoker set search_path = '' as $function$
declare
  properties jsonb := new.record->'properties';
  labels jsonb := new.record->'labels';
  record_owner text := properties->>'owner_id';
  record_id text := properties->>'id';
  node_type text := properties->>'node_type';
  record_status text := properties->>'status';
  egress text := properties->>'egress_policy';
  supersedes_id text := properties->>'supersedes_id';
  removed_rows bigint := 0;
begin
  if record_owner is distinct from 'owner-mvp' or record_id is null
     or length(record_id) < 1 or length(record_id) > 200
     or (labels ?| array['FounderGraphJob','InternalAudit'])
     or node_type = 'relation_assertion' then
    return new;
  end if;

  if egress = 'shareable' then
    if record_status in ('retracted','superseded','expired','cancelled','revoked','archived') then
      delete from nebula_graph.search_documents
        where owner_id=record_owner and node_id=record_id;
    end if;
    perform nebula_graph.enqueue_search_index_target(record_owner,record_id);
  else
    delete from nebula_graph.search_documents
      where owner_id=record_owner and node_id=record_id;
    get diagnostics removed_rows = row_count;
    if removed_rows > 0 or exists (
      select 1 from nebula_graph.search_index_queue
      where owner_id=record_owner and node_id=record_id
    ) then
      perform nebula_graph.enqueue_search_index_target(record_owner,record_id);
    end if;
  end if;

  if supersedes_id is not null and length(supersedes_id) between 1 and 200 then
    -- Superseding an entity invalidates its derived search text immediately.
    delete from nebula_graph.search_documents
      where owner_id=record_owner and node_id=supersedes_id;
    perform nebula_graph.enqueue_search_index_target(record_owner,supersedes_id);
  end if;
  return new;
end;
$function$;

revoke all on function nebula_graph.enqueue_search_index_target(text,text)
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
revoke all on function nebula_graph.enqueue_search_index_record()
  from public,anon,authenticated,service_role,nebula_graph_reader,nebula_graph_writer;
grant execute on function nebula_graph.enqueue_search_index_target(text,text) to nebula_graph_writer;
grant execute on function nebula_graph.enqueue_search_index_record() to nebula_graph_writer;

drop trigger if exists graph_runtime_node_search_index on nebula_graph.runtime_nodes;
create trigger graph_runtime_node_search_index
  after insert on nebula_graph.runtime_nodes
  for each row execute function nebula_graph.enqueue_search_index_record();
drop trigger if exists graph_aggregate_snapshot_search_index on nebula_graph.aggregate_snapshots;
create trigger graph_aggregate_snapshot_search_index
  after insert on nebula_graph.aggregate_snapshots
  for each row execute function nebula_graph.enqueue_search_index_record();

comment on table nebula_graph.search_index_queue is
  'Bounded owner-only work keys for current shareable MCP search indexing; contains no source text.';

commit;
