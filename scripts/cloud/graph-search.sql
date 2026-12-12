-- Private, shareable-only hybrid search index for the Postgres graph reader.
-- Apply after graph-runtime.sql and graph-aggregate.sql. Index maintenance is
-- transactional with graph writes; this migration intentionally stores no
-- local_only, stale, deleted, or relation-assertion text.
begin;

create schema if not exists nebula_search_extensions;
create extension if not exists vector with schema nebula_search_extensions;
create extension if not exists pgroonga with schema nebula_search_extensions;

create table nebula_graph.search_documents (
  owner_id text not null check (length(owner_id) between 1 and 128),
  element_id text not null check (length(element_id) between 1 and 512),
  node_id text not null check (length(node_id) between 1 and 200),
  node_type text not null check (length(node_type) between 1 and 64),
  search_text text not null check (length(search_text) between 1 and 16000),
  document_hash text not null check (document_hash ~ '^[a-f0-9]{64}$'),
  egress_policy text not null check (egress_policy = 'shareable'),
  is_current boolean not null check (is_current),
  deleted boolean not null check (not deleted),
  model_id text not null check (model_id = '@cf/baai/bge-m3'),
  embedding nebula_search_extensions.vector(1024) not null,
  primary key (owner_id, element_id),
  unique (owner_id, node_id),
  check (node_type <> 'relation_assertion')
);

create index search_documents_japanese
  on nebula_graph.search_documents
  using pgroonga (search_text nebula_search_extensions.pgroonga_text_full_text_search_ops_v2);
create index search_documents_embedding
  on nebula_graph.search_documents
  using hnsw (embedding nebula_search_extensions.vector_cosine_ops);

alter table nebula_graph.search_documents enable row level security;
create policy graph_search_documents_reader on nebula_graph.search_documents
  for select to nebula_graph_reader
  using (owner_id = 'owner-mvp' and egress_policy = 'shareable' and is_current and not deleted);

create function nebula_graph.search_candidates(
  p_owner text,
  p_query text,
  p_vector nebula_search_extensions.vector(1024)
) returns table(
  owner_id text,
  element_id text,
  node_id text,
  node_type text,
  search_text text,
  document_hash text,
  egress_policy text,
  is_current boolean,
  deleted boolean,
  model_id text,
  score double precision,
  keyword_rank bigint,
  semantic_rank bigint,
  keyword_relevance double precision
)
language sql stable security invoker set search_path = '' as $$
  with lexical_top as materialized (
    select d.owner_id, d.element_id, d.node_id,
      nebula_search_extensions.pgroonga_score(d.tableoid, d.ctid) as relevance
    from nebula_graph.search_documents d
    where d.owner_id = p_owner
      and d.egress_policy = 'shareable'
      and d.is_current
      and not d.deleted
      and d.node_type <> 'relation_assertion'
      and d.model_id = '@cf/baai/bge-m3'
      and d.search_text operator(nebula_search_extensions.&@~) p_query
    order by relevance desc, d.node_id
    limit 50
  ), lexical as (
    select m.owner_id, m.element_id, m.node_id, m.relevance,
      row_number() over (order by m.relevance desc, m.node_id) as rank
    from lexical_top m
  ), semantic_top as materialized (
    select d.owner_id, d.element_id, d.node_id,
      d.embedding operator(nebula_search_extensions.<=>) p_vector as distance
    from nebula_graph.search_documents d
    where d.owner_id = p_owner
      and d.egress_policy = 'shareable'
      and d.is_current
      and not d.deleted
      and d.node_type <> 'relation_assertion'
      and d.model_id = '@cf/baai/bge-m3'
    order by d.embedding operator(nebula_search_extensions.<=>) p_vector
    limit 50
  ), semantic as (
    select s.owner_id, s.element_id, s.node_id,
      row_number() over (order by s.distance, s.node_id) as rank
    from semantic_top s
  ), candidate_ids as (
    select owner_id, element_id, node_id from lexical
    union
    select owner_id, element_id, node_id from semantic
  ), fused as (
    select d.*, l.rank as keyword_rank, s.rank as semantic_rank, l.relevance,
      coalesce(1.0 / (60 + l.rank), 0) + coalesce(1.0 / (60 + s.rank), 0) as fusion
    from candidate_ids c
    join nebula_graph.search_documents d using (owner_id, element_id, node_id)
    left join lexical l using (owner_id, element_id, node_id)
    left join semantic s using (owner_id, element_id, node_id)
  )
  select f.owner_id, f.element_id, f.node_id, f.node_type, f.search_text,
    f.document_hash, f.egress_policy, f.is_current, f.deleted, f.model_id,
    f.fusion::double precision, f.keyword_rank, f.semantic_rank,
    f.relevance::double precision
  from fused f
  order by f.fusion desc, f.node_id
  limit 50;
$$;

comment on table nebula_graph.search_documents is
  'Owner-only index of current shareable MCP projection text; never store private or archived content.';
comment on function nebula_graph.search_candidates(text, text, nebula_search_extensions.vector) is
  'Owner/current/shareable filtered lexical+vector RRF candidates; caller revalidates record hash before rerank and projection.';

revoke all on table nebula_graph.search_documents
  from public, anon, authenticated, service_role, nebula_graph_reader, nebula_graph_writer;
revoke all on function nebula_graph.search_candidates(text, text, nebula_search_extensions.vector)
  from public, anon, authenticated, service_role, nebula_graph_reader, nebula_graph_writer;

grant usage on schema nebula_search_extensions to nebula_graph_reader;
grant select on nebula_graph.search_documents to nebula_graph_reader;
grant execute on function nebula_graph.search_candidates(text, text, nebula_search_extensions.vector)
  to nebula_graph_reader;

commit;
