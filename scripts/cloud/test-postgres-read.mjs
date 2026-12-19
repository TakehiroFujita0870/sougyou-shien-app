import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { setTimeout } from 'node:timers/promises';

const docker = process.env.NEBULA_DOCKER_CLI || 'docker';
const container = 'nebula-postgres-read-' + process.pid;
const source = readFileSync(new URL('../../backend/nebula/founder_graph_postgres_read.py', import.meta.url), 'utf8');
const statusSource = readFileSync(new URL('../../backend/nebula/founder_graph_postgres_status.py', import.meta.url), 'utf8');
const mcpSource = readFileSync(new URL('../../backend/nebula/founder_graph_postgres_mcp_read.py', import.meta.url), 'utf8');
const briefSource = readFileSync(new URL('../../backend/nebula/founder_graph_postgres_brief_read.py', import.meta.url), 'utf8');
const backupSource = readFileSync(new URL('../../backend/nebula/founder_graph_postgres_backup.py', import.meta.url), 'utf8');
const wanted = new Set(['_HOME', '_BRIEFS', '_GRAPH_NODES', '_GRAPH_EDGES', '_CITATIONS', '_FACET_NODES', 'OVERVIEW_SQL', 'JOB_COUNTS_SQL', '_FETCH_FAMILY', '_FETCH_MANY_TARGETS', '_BRIEF_ROOT', '_BRIEF_HISTORY', 'EXPORT_SQL']);
const queries = new Map([...(source + '\n' + statusSource + '\n' + mcpSource + '\n' + briefSource + '\n' + backupSource).matchAll(/^([_A-Z]+)\s*=\s*"""([\s\S]*?)"""/gm)]
  .map(([, name, sql]) => [name, sql]));
let started = false;
let currentQuery = 'setup';

function run(args, input, allowFailure = false) {
  const result = spawnSync(docker, args, { input, encoding: 'utf8', windowsHide: true });
  if (!allowFailure && result.status !== 0) throw new Error('isolated Postgres command failed');
  return result.status;
}

try {
  if (queries.size !== wanted.size || [...wanted].some(name => !queries.has(name))) {
    throw new Error('expected read query constants were not found');
  }
  run(['run', '--rm', '-d', '--name', container, '--label', 'nebula.purpose=postgres-read-compile',
    '--network', 'none', '--hostname', 'localhost', '-e', 'POSTGRES_HOST_AUTH_METHOD=trust', 'postgres:17-alpine']);
  started = true;
  let ready = false;
  for (let attempt = 0; attempt < 60; attempt++) {
    if (run(['exec', container, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres'], undefined, true) === 0) {
      ready = true;
      break;
    }
    await setTimeout(500);
  }
  if (!ready) throw new Error('isolated Postgres readiness failed');
  const sql = text => run(['exec', '-i', container, 'psql', '-U', 'postgres', '-v', 'ON_ERROR_STOP=1', '-qAt'], text);
  const readRows = text => {
    const result = spawnSync(docker, ['exec', '-i', container, 'psql', '-U', 'postgres', '-v', 'ON_ERROR_STOP=1', '-qAt'],
      { input: text, encoding: 'utf8', windowsHide: true });
    if (result.status !== 0) throw new Error('isolated Postgres query failed');
    return result.stdout.trim().split(/\r?\n/).filter(Boolean);
  };
  sql('CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN; CREATE ROLE service_role NOLOGIN;');
  sql(readFileSync(new URL('./graph-store.sql', import.meta.url), 'utf8'));
  sql(readFileSync(new URL('./graph-reader.sql', import.meta.url), 'utf8'));
  sql(readFileSync(new URL('./graph-runtime.sql', import.meta.url), 'utf8'));
  sql(readFileSync(new URL('./graph-runtime.test.sql', import.meta.url), 'utf8'));
  for (const file of ['graph-aggregate.sql', 'graph-runtime-integrity.sql', 'graph-backup-reader.sql']) {
    sql(readFileSync(new URL('./' + file, import.meta.url), 'utf8'));
  }
  const values = {
    owner_id: "'owner-mvp'",
    node_types: 'ARRAY[]::text[]',
    visible_kinds: 'ARRAY[]::text[]',
    ids: 'ARRAY[]::text[]',
    evidence_ids: 'ARRAY[]::text[]',
    non_current: 'ARRAY[]::text[]',
    node_id: "'synthetic-node'",
    node_ids: 'ARRAY[]::text[]',
    target_limit: '2',
    root_id: "'synthetic-brief-root'",
    brief_id: "'synthetic-brief-version'",
    max_depth: '128',
    row_limit: '1001',
  };
  for (const [name, raw] of queries) {
    currentQuery = name;
    let compiled = raw;
    for (const [key, value] of Object.entries(values)) compiled = compiled.replaceAll('%(' + key + ')s', value);
    if (/%\([a-z_]+\)s/.test(compiled)) throw new Error('unknown bound parameter in ' + name);
    sql('SET ROLE nebula_graph_reader;\nSELECT count(*) FROM (\n' + compiled + '\n) AS read_query_compile_check;');
  }
  // Exercise the actual reader policies, version views and a multi-report batch.
  // Duplicate links must remain countable, even if they lead to identical JSON.
  currentQuery = 'batched-citation-lineage';
  sql(`INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records,applied)
      VALUES('nodes-900009','nodes',repeat('9',64),1,384,true),
            ('relationships-900009','relationships',repeat('a',64),1,259,true);
    INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line)
    SELECT id,'nodes-900009',jsonb_build_object('element_id',id,'record_type','node',
      'labels',jsonb_build_array(label),'properties',jsonb_build_object('id',id,
      'owner_id',CASE WHEN i=7 THEN 'other-owner' ELSE 'owner-mvp' END,
      'claim_id','claim-'||i,'source_id','src-'||i,'status','active','payload_json','{}'))::text
    FROM generate_series(1,64) i CROSS JOIN (VALUES ('ev-','Evidence'),('claim-','Claim'),
        ('ch-','ContentChunk'),('rev-','SourceRevision'),('old-','SourceRevision'),('src-','Source')) kinds(prefix,label)
    CROSS JOIN LATERAL (SELECT prefix||i AS id) n;
    INSERT INTO nebula_graph.relationships(element_id,import_chunk_id,source_element_id,target_element_id,raw_line)
    SELECT id,'relationships-900009',src,dst,jsonb_build_object('element_id',id,'record_type','relationship',
      'type',kind,'start_node_element_id',src,'end_node_element_id',dst,'properties','{}'::jsonb)::text
    FROM generate_series(1,64) i CROSS JOIN (VALUES
      (1,'ev-','ch-','EVIDENCE_FROM'),(2,'rev-','ch-','HAS_CHUNK'),
      (3,'src-','rev-','HAS_SOURCE_REVISION'),(4,'src-','rev-','CURRENT_SOURCE_REVISION'),
      (5,'ev-','ch-','EVIDENCE_FROM'),(6,'src-','old-','CURRENT_SOURCE_REVISION'),
      (7,'rev-','ch-','HAS_CHUNK'),(8,'src-','rev-','HAS_SOURCE_REVISION')) edges(k,a,b,kind)
    CROSS JOIN LATERAL (SELECT 'link-'||i||'-'||k id,a||i src,b||i dst) rel
    WHERE (k<=4 AND NOT (i=4 AND k=3)) OR (i,k) IN ((2,5),(3,6),(5,7),(6,8));`);
  const citationQuery = queries.get('_CITATIONS').replaceAll('%(owner_id)s', values.owner_id)
    .replaceAll('%(evidence_ids)s', "ARRAY(SELECT 'ev-'||i FROM generate_series(1,64) i)");
  const citations = readRows(`SET ROLE nebula_graph_reader; SET statement_timeout='5s';
    SELECT evidence_id,evidence_edge_count,revision_edge_count,source_history_edge_count,
      source_current_edge_count,source_current_edge_total,jsonb_array_length(lineages),claim_id
    FROM (${citationQuery}) q ORDER BY evidence_id;`);
  const exceptions = { 2: '2|2|2|2|1|1', 3: '1|1|1|1|2|1', 4: '1|1|0|1|1|0',
    5: '1|2|2|2|1|1', 6: '1|1|2|1|1|1' };
  if (citations.length !== 63) throw new Error('unexpected owner citation count');
  for (let i = 1; i <= 64; i++) {
    if (i !== 7 && !citations.includes(`ev-${i}|${exceptions[i] ?? '1|1|1|1|1|1'}|claim-${i}`)) {
      throw new Error('citation link count, lineage or claim mismatch');
    }
  }
  // PersonAsset.kind is in payload_json, never in the scalar properties.
  currentQuery = 'nonempty-person-family';
  sql(`INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records,applied)
    VALUES('nodes-900002','nodes',repeat('2',64),1,4,true);
    INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line)
    SELECT element_id,'nodes-900002',jsonb_build_object('element_id',element_id,'record_type','node',
      'labels',jsonb_build_array('Person'),'properties',jsonb_build_object('id',id,'owner_id',owner_id,
       'node_type','person','revision',revision,'supersedes_id',parent,'status','active','egress_policy','shareable',
       'payload_json',jsonb_build_object('kind','person')::text))::text
    FROM (VALUES('sql-person-root','sql-person-root','owner-mvp',1,NULL::text),
      ('sql-person-child','sql-person-child','owner-mvp',2,'sql-person-root'),
      ('sql-person-foreign','sql-person-foreign','other-owner',1,NULL::text),
      ('sql-person-foreign-child','sql-person-foreign-child','other-owner',2,'sql-person-root')) x(element_id,id,owner_id,revision,parent);`);
  for (const [id, expectedCount] of [['sql-person-root', 2], ['sql-person-child', 2], ['sql-person-foreign', 0]]) {
    let query = queries.get('_FETCH_FAMILY');
    for (const [key, value] of Object.entries({ ...values, node_id: `'${id}'` })) query = query.replaceAll('%(' + key + ')s', value);
    sql(`SET ROLE nebula_graph_reader; DO $contract$ BEGIN
      IF (SELECT count(*) FROM (${query}) AS family_rows) <> ${expectedCount} THEN
        RAISE EXCEPTION 'Person family SQL contract failed'; END IF;
      END $contract$;`);
  }
  // Brief history reads only one owner-scoped Idea lineage root, in revision order.
  currentQuery = 'nonempty-brief-history';
  sql(`INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records,applied)
    VALUES('nodes-900003','nodes',repeat('3',64),1,4,true);
    INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line)
    SELECT element_id,'nodes-900003',jsonb_build_object('element_id',element_id,'record_type','node',
      'labels',jsonb_build_array('IdeaBriefVersion'),'properties',jsonb_build_object('id',id,
       'owner_id',owner_id,'node_type','idea_brief_version','revision',revision,
       'idea_lineage_root_id',root_id,'supersedes_id',parent,'egress_policy','shareable',
       'payload_json',jsonb_build_object('id',id,'owner_id',owner_id,
         'idea_lineage_root_id',root_id,'revision',revision,'supersedes_id',parent)::text))::text
    FROM (VALUES
      ('sql-brief-a-v2','sql-brief-a-v2','owner-mvp','sql-brief-root-a',2,'sql-brief-a-v1'),
      ('sql-brief-a-v1','sql-brief-a-v1','owner-mvp','sql-brief-root-a',1,NULL::text),
      ('sql-brief-b-v1','sql-brief-b-v1','owner-mvp','sql-brief-root-b',1,NULL::text),
      ('sql-brief-foreign-v1','sql-brief-foreign-v1','other-owner','sql-brief-root-a',1,NULL::text)
    ) x(element_id,id,owner_id,root_id,revision,parent);`);
  currentQuery = 'brief-revision-overflow-fixture';
  sql(`INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records,applied)
    VALUES('nodes-900005','nodes',repeat('5',64),1,1,true);
    INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line)
    VALUES('sql-brief-overflow-v1','nodes-900005',jsonb_build_object('element_id','sql-brief-overflow-v1',
      'record_type','node','labels',jsonb_build_array('IdeaBriefVersion'),'properties',jsonb_build_object(
       'id','sql-brief-overflow-v1','owner_id','owner-mvp','node_type','idea_brief_version',
       'revision','999999999999999999999999','idea_lineage_root_id','sql-brief-overflow-root',
       'egress_policy','shareable','payload_json',jsonb_build_object('id','sql-brief-overflow-v1',
         'owner_id','owner-mvp','revision','999999999999999999999999',
         'idea_lineage_root_id','sql-brief-overflow-root')::text))::text);`);
  const briefQuery = (owner, root) => {
    let query = queries.get('_BRIEF_HISTORY');
    for (const [key, value] of Object.entries({ ...values, owner_id: `'${owner}'`, root_id: `'${root}'` })) {
      query = query.replaceAll('%(' + key + ')s', value);
    }
    return query;
  };
  const rootAQuery = briefQuery('owner-mvp', 'sql-brief-root-a');
  const rootBQuery = briefQuery('owner-mvp', 'sql-brief-root-b');
  const foreignQuery = briefQuery('other-owner', 'sql-brief-root-a');
  const overflowBriefQuery = briefQuery('owner-mvp', 'sql-brief-overflow-root');
  const homeBriefQuery = queries.get('_BRIEFS').replaceAll('%(owner_id)s', "'owner-mvp'");
  const lookupRoot = (id) => queries.get('_BRIEF_ROOT')
    .replaceAll('%(owner_id)s', "'owner-mvp'").replaceAll('%(brief_id)s', `'${id}'`);
  if (readRows(`SET ROLE nebula_graph_reader; SELECT root_id FROM (${lookupRoot('sql-brief-a-v2')}) AS b`).join(',') !== 'sql-brief-root-a'
      || readRows(`SET ROLE nebula_graph_reader; ${lookupRoot('sql-brief-foreign-v1')}`).length) {
    throw new Error('owner-scoped provenance lookup did not isolate the report lineage');
  }
  sql(`SET ROLE nebula_graph_reader; DO $contract$ BEGIN
    IF (SELECT count(*) FROM (${rootAQuery}) AS brief_rows) <> 2
      OR (SELECT max(revision) FROM (${rootAQuery}) AS brief_rows) <> 2 THEN
      RAISE EXCEPTION 'owner root Brief history SQL contract failed'; END IF;
    IF (SELECT count(*) FROM (${rootBQuery}) AS brief_rows) <> 1 THEN
      RAISE EXCEPTION 'Brief root bound SQL contract failed'; END IF;
    IF (SELECT count(*) FROM (${foreignQuery}) AS brief_rows) <> 0 THEN
      RAISE EXCEPTION 'Brief owner RLS SQL contract failed'; END IF;
    IF (SELECT count(*) FROM (${overflowBriefQuery}) AS brief_rows) <> 1
      OR (SELECT revision IS NOT NULL FROM (${overflowBriefQuery}) AS brief_rows) THEN
      RAISE EXCEPTION 'Brief revision overflow must fail closed without SQL error'; END IF;
    END $contract$;`);
  const briefFrom = rootAQuery.indexOf('FROM nebula_graph.read_nodes n');
  if (briefFrom < 0) throw new Error('Brief history query source was not found');
  const orderedBriefIds = readRows(`SET ROLE nebula_graph_reader;\nSELECT props.p->>'id' AS id ${rootAQuery.slice(briefFrom)}`);
  if (orderedBriefIds.join(',') !== 'sql-brief-a-v1,sql-brief-a-v2') {
    throw new Error('Brief history SQL did not return ascending revision order');
  }
  const homeBriefRows = readRows(`SET ROLE nebula_graph_reader;\n${homeBriefQuery}`);
  const homeRootAIds = homeBriefRows.map(row => row.split('|'))
    .filter(row => row[2] === 'sql-brief-root-a').map(row => row[0]);
  if (homeRootAIds.join(',') !== 'sql-brief-a-v2,sql-brief-a-v1') {
    throw new Error('home Brief SQL did not return descending revision order');
  }
  currentQuery = 'nonempty-node-revision-overflow';
  sql(`INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records,applied)
    VALUES('nodes-900004','nodes',repeat('4',64),1,1,true);
    INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line)
    VALUES('sql-revision-overflow','nodes-900004',jsonb_build_object('element_id','sql-revision-overflow',
      'record_type','node','labels',jsonb_build_array('Asset'),'properties',jsonb_build_object(
       'id','sql-revision-overflow','owner_id','owner-mvp','node_type','asset',
       'revision','999999999999999999999999','status','active','egress_policy','shareable',
       'payload_json',jsonb_build_object('id','sql-revision-overflow','owner_id','owner-mvp',
         'revision','999999999999999999999999','status','active','egress_policy','shareable')::text))::text);`);
  const overflowNodeQuery = queries.get('_FETCH_FAMILY').replaceAll('%(owner_id)s', "'owner-mvp'")
    .replaceAll('%(node_id)s', "'sql-revision-overflow'").replaceAll('%(max_depth)s', '128').replaceAll('%(row_limit)s', '1001');
  const overflowHomeBriefQuery = homeBriefQuery;
  const overflowFacetQuery = queries.get('_FACET_NODES')
    .replaceAll('%(owner_id)s', "'owner-mvp'").replaceAll('%(non_current)s', 'ARRAY[]::text[]');
  sql(`SET ROLE nebula_graph_reader; DO $contract$ BEGIN
    IF (SELECT count(*) FROM (${overflowNodeQuery}) AS family_rows) <> 1
      OR (SELECT revision IS NOT NULL FROM (${overflowNodeQuery}) AS family_rows) THEN
      RAISE EXCEPTION 'node revision overflow must fail closed without SQL error'; END IF;
    IF NOT EXISTS (SELECT 1 FROM (${overflowHomeBriefQuery}) AS brief_rows
      WHERE id='sql-brief-overflow-v1' AND revision IS NULL) THEN
      RAISE EXCEPTION 'home Brief revision overflow must fail closed without SQL error'; END IF;
    IF NOT EXISTS (SELECT 1 FROM (${overflowFacetQuery}) AS facet_rows
      WHERE id='sql-revision-overflow' AND revision IS NULL) THEN
      RAISE EXCEPTION 'Facet revision overflow must fail closed without SQL error'; END IF;
    END $contract$;`);
  currentQuery = 'nonempty-backup-export';
  sql(`INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records,applied)
    VALUES('nodes-900007','nodes',repeat('7',64),1,1,true),('nodes-900008','nodes',repeat('8',64),1,1,true);
    INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line)
    SELECT id,chunk,jsonb_build_object('element_id',id,'record_type','node','labels',jsonb_build_array('Source'),
      'properties',jsonb_build_object('id',id,'owner_id',owner,'note','合成資料・改行は保持','egress_policy','local_only'))::text
    FROM (VALUES('backup-owner','nodes-900007','owner-mvp'),('backup-foreign','nodes-900008','other-owner')) x(id,chunk,owner);
    INSERT INTO nebula_graph.runtime_receipts(owner_id,idempotency_key,operation,fingerprint,receipt)
    VALUES('owner-mvp','backup-owner-receipt','synthetic',repeat('a',64),'{}'),
      ('other-owner','backup-foreign-receipt','synthetic',repeat('b',64),'{}');`);
  let exportQuery = queries.get('EXPORT_SQL');
  for (const [key, value] of Object.entries(values)) exportQuery = exportQuery.replaceAll('%(' + key + ')s', value);
  const exportRows = readRows('SET ROLE nebula_graph_reader;\nSELECT row_to_json(export_rows)::text FROM (\n' + exportQuery + '\n) export_rows;')
    .map(line => JSON.parse(line));
  const exported = exportRows.map(row => JSON.parse(row.frame));
  const records = exported.filter(frame => frame.type === 'record');
  const trailer = exported.at(-1);
  const digest = createHash('sha256').update(exportRows.filter(row => row.frame_order === 1).map(row => row.frame + '\n').join('')).digest('hex');
  const tableCounts = {};
  for (const record of records) tableCounts[record.table] = (tableCounts[record.table] ?? 0) + 1;
  const backupChecks = {
    envelope: exportRows[0]?.frame_order === 0 && exportRows.at(-1)?.frame_order === 2,
    hash: trailer.records_sha256 === digest,
    count: trailer.record_count === records.length,
    tableCounts: JSON.stringify(Object.entries(tableCounts).sort()) === JSON.stringify(Object.entries(trailer.table_counts).sort()),
    owner: !records.some(frame => JSON.stringify(frame).includes('other-owner') || JSON.stringify(frame).includes('backup-foreign')),
    receipt: records.some(frame => frame.table === 'runtime_receipts' && frame.record.idempotency_key === 'backup-owner-receipt'),
    unicode: records.some(frame => frame.table === 'nodes' && frame.record.raw_line.includes('合成資料')),
    generatedColumns: !records.some(frame => ['nodes', 'relationships'].includes(frame.table) && 'record' in frame.record),
  };
  if (Object.values(backupChecks).some(passed => !passed)) {
    currentQuery += ':' + Object.entries(backupChecks).filter(([, passed]) => !passed).map(([name]) => name).join(',');
    throw new Error('backup owner/frame/hash contract failed');
  }
  console.log('Postgres read SQL compile: PASS (' + wanted.size + ' queries; bounded families and owner-only backup frames checked)');
} catch {
  console.error('Postgres read SQL compile: FAIL (' + currentQuery + ')');
  process.exitCode = 1;
} finally {
  if (started) run(['stop', container], undefined, true);
}
