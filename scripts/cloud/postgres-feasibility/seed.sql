-- Synthetic identities only. Execute after setup; verify.sql is a separate call.
begin;
do $$
declare
  owner_a constant uuid := '00000000-0000-4000-8000-000000000001';
  owner_b constant uuid := '00000000-0000-4000-8000-000000000002';
  report constant text := E'# 架空の飲食支援案\n\n## エグゼクティブサマリー\n料理に合わせた日本酒を提案する。\n\n[架空出典](https://example.com/nebula-feasibility)\n\n```mermaid\ngraph LR\n A[飲食店] --> B[銘柄提案]\n```';
begin
  perform nebula_feasibility.write_node(owner_a, 'idea', 'Idea', report, true, 0, 'idea-1');
  perform nebula_feasibility.write_node(owner_a, 'idea', 'Idea', report, true, 0, 'idea-1');
  perform nebula_feasibility.write_node(owner_a, 'criterion', 'Asset', '小さく試す判断基準', true, 0, 'criterion-1');
  perform nebula_feasibility.write_node(owner_a, 'source', 'Source', '架空の出典', true, 0, 'source-1');
  perform nebula_feasibility.write_node(owner_a, 'private', 'Asset', '架空の非共有メモ', false, 0, 'private-1');
  perform nebula_feasibility.write_node(owner_a, 'deleted', 'Asset', '架空の削除済みメモ', true, 0, 'deleted-1');
  perform nebula_feasibility.write_node(owner_b, 'other', 'Asset', '架空の他所有者メモ', true, 0, 'other-1');
  perform nebula_feasibility.write_node(owner_b, 'other-source', 'Source', '架空の他所有者出典', true, 0, 'other-source-1');
  update nebula_feasibility.nodes set deleted = true where owner_id = owner_a and id = 'deleted';
  insert into nebula_feasibility.relations
    (owner_id,id,source_id,target_id,predicate,basis_node_id,basis_revision,quote,shareable,active,expires_at)
  values
    (owner_a,'valid','idea','criterion','REUSES','idea',1,'日本酒',true,true,null),
    (owner_a,'hop-2','criterion','source','DERIVED_FROM','idea',1,'日本酒',true,true,null),
    (owner_a,'cycle','source','idea','RELATES_TO','idea',1,'日本酒',true,true,null),
    (owner_a,'short-cycle','criterion','idea','RELATES_TO','idea',1,'日本酒',true,true,null),
    (owner_b,'other-valid','other','other-source','DERIVED_FROM','other',1,'他所有者',true,true,null),
    (owner_a,'private','idea','private','REUSES','idea',1,'日本酒',true,true,null),
    (owner_a,'deleted','idea','deleted','REUSES','idea',1,'日本酒',true,true,null),
    (owner_a,'inactive','source','criterion','REQUIRES_CAPABILITY','idea',1,'日本酒',true,false,null),
    (owner_a,'expired','source','criterion','REUSES','idea',1,'日本酒',true,true,now()-interval '1 day'),
    (owner_a,'bad-quote','source','criterion','DERIVED_FROM','idea',1,'本文に存在しない引用',true,true,null),
    (owner_a,'private-basis','source','criterion','RELATES_TO','private',1,'非共有',true,true,null);
end;
$$;
select 'synthetic_seed_ready_to_commit' as status;
commit;
