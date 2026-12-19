-- Synthetic assertions. Earlier fixtures supply idea-0 and report-1.
insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
  values ('owner-mvp','facet-x','facet','facet-x',1,'active',now()),
         ('owner-mvp','rel-1','relation_assertion','rel-family',1,'proposed',now());
insert into facets(owner_id,id,namespace,value,normalized_value)
  values ('owner-mvp','facet-x','market','Food','food');
insert into relations(owner_id,id,from_kind,from_id,predicate,to_kind,to_id,basis,
                      report_id,report_revision,section_no,valid_from)
  values ('owner-mvp','rel-1','idea','idea-0','CLASSIFIED_AS','facet','facet-x',
          'brief_hypothesis','report-1',1,0,now());
set constraints all immediate;
set constraints all deferred;

select pg_temp.reject($q$update relations set predicate='REUSES' where id='rel-1'$q$,'23514');
select pg_temp.reject($q$
  insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
    values ('owner-mvp','bad-rel','relation_assertion','bad-rel',1,'proposed',now());
  insert into relations(owner_id,id,from_kind,from_id,predicate,to_kind,to_id,basis,
                        report_id,report_revision,section_no,valid_from)
    values ('owner-mvp','bad-rel','idea','other-0','CLASSIFIED_AS','facet','facet-x',
            'brief_hypothesis','report-1',1,0,now())$q$,'23503');

insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
  values ('owner-mvp','rel-proof','relation_assertion','proof-family',1,'confirmed',now());
insert into relations(owner_id,id,from_kind,from_id,predicate,to_kind,to_id,basis,
                      report_id,report_revision,section_no,valid_from)
  values ('owner-mvp','rel-proof','idea','idea-0','ADDRESSES','claim','cl',
          'external_evidence','report-2',2,0,now());
insert into relation_evidence values ('owner-mvp','rel-proof','ev',0);
set constraints all immediate;
commit;
set constraints all deferred;
select pg_temp.reject($q$insert into relation_evidence values ('owner-mvp','rel-proof','old-ev',1)$q$,'23514');
select pg_temp.reject($q$
  insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
    values ('owner-mvp','no-proof','relation_assertion','no-proof',1,'confirmed',now());
  insert into relations(owner_id,id,from_kind,from_id,predicate,to_kind,to_id,basis,valid_from)
    values ('owner-mvp','no-proof','idea','idea-0','ADDRESSES','claim','cl','external_evidence',now())
  $q$,'23514');
select pg_temp.reject($q$
  insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
    values ('owner-mvp','wrong-rev','relation_assertion','wrong-rev',1,'proposed',now());
  insert into relations(owner_id,id,from_kind,from_id,predicate,to_kind,to_id,basis,
                        report_id,report_revision,section_no,valid_from)
    values ('owner-mvp','wrong-rev','idea','idea-0','CLASSIFIED_AS','facet','facet',
            'brief_hypothesis','report-1',2,0,now())$q$,'23514');
select pg_temp.reject($q$
  insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
    values ('owner-mvp','bad-quote','relation_assertion','bad-quote',1,'proposed',now());
  insert into relations(owner_id,id,from_kind,from_id,predicate,to_kind,to_id,basis,
                        report_id,report_revision,section_no,quote_start,quote_end,valid_from)
    values ('owner-mvp','bad-quote','idea','idea-0','CLASSIFIED_AS','facet','facet',
            'brief_hypothesis','report-1',1,0,0,100,now())$q$,'23514');
select pg_temp.reject($q$
  insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
    values ('owner-mvp','bad-hypothesis','relation_assertion','bad-hypothesis',1,'proposed',now());
  insert into relations(owner_id,id,from_kind,from_id,predicate,to_kind,to_id,basis,
                        report_id,report_revision,section_no,valid_from)
    values ('owner-mvp','bad-hypothesis','idea','idea-0','CLASSIFIED_AS','facet','facet',
            'brief_hypothesis','report-1',1,0,now());
  insert into relation_evidence values ('owner-mvp','bad-hypothesis','ev',0)
  $q$,'23514');
select pg_temp.reject($q$
  insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
    values ('owner-mvp','bad-kind','relation_assertion','bad-kind',1,'proposed',now());
  insert into relations(owner_id,id,from_kind,from_id,predicate,to_kind,to_id,basis,valid_from)
    values ('owner-mvp','bad-kind','asset','idea-0','REUSES','facet','facet','external_evidence',now())
  $q$,'23503');
select pg_temp.reject($q$
  insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
    values ('owner-mvp','bad-time','relation_assertion','bad-time',1,'proposed',now());
  insert into relations(owner_id,id,from_kind,from_id,predicate,to_kind,to_id,basis,valid_from,expires_at)
    values ('owner-mvp','bad-time','idea','idea-0','CLASSIFIED_AS','facet','facet',
            'external_evidence',now(),now())
  $q$,'23514');
-- Preserve a legacy reference without claiming that it is shareable proof.
insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
  values ('owner-mvp','legacy-rel','relation_assertion','legacy-rel',1,'proposed',now());
insert into relations(owner_id,id,from_kind,from_id,predicate,to_kind,to_id,basis,valid_from)
  values ('owner-mvp','legacy-rel','idea','idea-0','ADDRESSES','claim','cl','external_evidence',now());
insert into relation_evidence values ('owner-mvp','legacy-rel','old-ev',0);
insert into record_versions(owner_id,id,kind,family_id,revision,status,created_at)
  values ('owner-mvp','legacy-address','relation_assertion','legacy-address',1,'proposed',now());
insert into relations(owner_id,id,from_kind,from_id,predicate,to_kind,to_id,basis,
                      report_id,section_no,valid_from)
  values ('owner-mvp','legacy-address','idea','idea-0','ADDRESSES','claim','cl',null,
          'report-2',0,now());
insert into relation_evidence values ('owner-mvp','legacy-address','ev',0);
set constraints all immediate;
commit;
do $$
begin
  if not exists (select from relation_evidence where relation_id='legacy-rel' and evidence_id='old-ev')
    or (select egress_policy from record_versions where id='old-ev') <> 'local_only'
    or not exists (select from relations where id='legacy-address' and basis is null and report_revision is null)
  then raise exception 'legacy proof was not preserved privately'; end if;
end $$;
