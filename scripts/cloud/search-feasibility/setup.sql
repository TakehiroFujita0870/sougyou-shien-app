begin;
create schema nebula_search_extensions;
comment on schema nebula_search_extensions is 'Nebula M-0 synthetic Japanese search spike';
revoke all on schema nebula_search_extensions from public, anon, authenticated;
create extension vector with schema nebula_search_extensions;
create extension pgroonga with schema nebula_search_extensions;
create table nebula_feasibility.search_documents (
  owner_id uuid not null,
  id text not null,
  body text not null,
  shareable boolean not null default false,
  deleted boolean not null default false,
  is_current boolean not null default true,
  model text not null check (model='@cf/baai/bge-m3'),
  embedding nebula_search_extensions.vector(1024) not null,
  primary key (owner_id,id)
);
alter table nebula_feasibility.search_documents enable row level security;
revoke all on nebula_feasibility.search_documents from public,anon,authenticated;
create index search_documents_japanese on nebula_feasibility.search_documents
  using pgroonga (body nebula_search_extensions.pgroonga_text_full_text_search_ops_v2);

create function nebula_feasibility.search_candidates(
  p_owner uuid, p_query text, p_vector nebula_search_extensions.vector(1024)
) returns table(id text,body text,score double precision,keyword_rank bigint,semantic_rank bigint,keyword_relevance double precision)
language sql stable security invoker set search_path='' set enable_seqscan=off as $$
  with visible as materialized (
    select d.* from nebula_feasibility.search_documents d
    where d.owner_id=p_owner and d.shareable and not d.deleted and d.is_current
      and d.model='@cf/baai/bge-m3'
  ), lexical_matches as materialized (
    select d.id,nebula_search_extensions.pgroonga_score(d.tableoid,d.ctid) as relevance
    from nebula_feasibility.search_documents d
    where d.owner_id=p_owner and d.shareable and not d.deleted and d.is_current
      and d.model='@cf/baai/bge-m3'
      and d.body operator(nebula_search_extensions.&@~) p_query
  ), lexical as (
    select m.id,m.relevance,row_number() over(order by m.relevance desc,m.id) as rank
    from lexical_matches m
  ), semantic as (
    select v.id,row_number() over(order by
      v.embedding operator(nebula_search_extensions.<=>) p_vector,v.id) as rank
    from visible v
  ), fused as (
    select v.id,v.body,l.rank as kr,s.rank as sr,l.relevance,
      coalesce(1.0/(60+l.rank),0)+coalesce(1.0/(60+s.rank),0) as fusion
    from visible v left join lexical l on l.id=v.id left join semantic s on s.id=v.id
  ) select f.id,f.body,f.fusion::double precision,f.kr,f.sr,f.relevance::double precision
    from fused f order by f.fusion desc,f.id limit 40;
$$;
revoke all on function nebula_feasibility.search_candidates(uuid,text,nebula_search_extensions.vector)
  from public,anon,authenticated;
commit;
