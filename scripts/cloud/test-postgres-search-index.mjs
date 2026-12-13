import { spawn, spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { setTimeout } from 'node:timers/promises';

const docker = process.env.NEBULA_DOCKER_CLI || 'docker';
const container = 'nebula-postgres-search-index-' + process.pid;
const image = 'public.ecr.aws/supabase/postgres:17.12.0.002';
const indexSource = readFileSync(new URL('../../backend/nebula/founder_graph_postgres_index.py', import.meta.url), 'utf8');
const wanted = new Set(['_EXPIRE_EXHAUSTED', '_CLAIM_QUEUE', '_BACKFILL_PAGE', '_BACKFILL_ENQUEUE', '_LEASED_ITEM', '_FAIL_QUEUE', '_REQUEUE_CHANGED', '_SOURCE_GENERATION', '_LOCK_SOURCE_GENERATION', '_INDEX_NODE_IDENTITY']);
const queries = new Map([...indexSource.matchAll(/^([_A-Z]+)\s*=\s*"""([\s\S]*?)"""/gm)]
  .filter(([, name]) => wanted.has(name)).map(([, name, sql]) => [name, sql]));
let started = false;
let currentCheck = 'setup';
let lastDatabaseError = '';

function run(args, input, allowFailure = false) {
  const result = spawnSync(docker, args, { input, encoding: 'utf8', windowsHide: true });
  if (!allowFailure && result.status !== 0) {
    lastDatabaseError = result.stderr.trim().slice(-1400);
    throw new Error('isolated Postgres index command failed');
  }
  return result;
}

function startPsqlSession(input, readyMarker) {
  const child = spawn(docker, ['exec', '-i', container, 'psql', '-U', 'postgres',
    '-v', 'ON_ERROR_STOP=1', '-qAt'], { windowsHide: true, stdio: ['pipe', 'pipe', 'pipe'] });
  let stdout = '';
  let stderr = '';
  let readyResolve;
  let readyReject;
  const ready = new Promise((resolve, reject) => {
    readyResolve = resolve;
    readyReject = reject;
  });
  const done = new Promise(resolve => {
    child.stdout.on('data', chunk => {
      stdout += chunk.toString();
      if (stdout.includes(readyMarker)) readyResolve();
    });
    child.stderr.on('data', chunk => { stderr += chunk.toString(); });
    child.on('error', error => {
      readyReject(error);
      resolve({ status: null, stdout, stderr });
    });
    child.on('close', status => {
      if (!stdout.includes(readyMarker)) readyReject(new Error('lock holder exited before its marker'));
      resolve({ status, stdout, stderr });
    });
  });
  child.stdin.end(input);
  return { ready, done, kill: () => child.kill() };
}

function quote(value) {
  return "'" + String(value).replaceAll("'", "''") + "'";
}

function compile(query, values) {
  let result = query;
  for (const [key, value] of Object.entries(values)) {
    result = result.replaceAll('%(' + key + ')s', value === null ? 'NULL' : typeof value === 'number' ? String(value) : quote(value));
  }
  if (/%\([a-z_]+\)s/.test(result)) throw new Error('unbound index query parameter');
  return result;
}

function record(elementId, id, nodeType, { egress = 'shareable', supersedes = null, labels = null, status = 'active' } = {}) {
  const nodeLabels = labels ?? [nodeType === 'source' ? 'Source' : nodeType === 'idea' ? 'Idea' : 'Synthetic'];
  const properties = {
    id,
    owner_id: 'owner-mvp',
    node_type: nodeType,
    status,
    revision: 1,
    supersedes_id: supersedes,
    egress_policy: egress,
    payload_json: JSON.stringify({ id, owner_id: 'owner-mvp', node_type: nodeType, status,
      revision: 1, supersedes_id: supersedes, egress_policy: egress }),
  };
  return { element_id: elementId, record_type: 'node', labels: nodeLabels, properties };
}

try {
  if (queries.size !== wanted.size || [...wanted].some(name => !queries.has(name))) {
    throw new Error('expected index SQL constants were not found');
  }
  run(['run', '--rm', '-d', '--name', container, '--label', 'nebula.purpose=graph-search-index-queue-compile',
    '--network', 'none', '--hostname', 'localhost', '-e', 'POSTGRES_HOST_AUTH_METHOD=trust', image]);
  started = true;
  let ready = false;
  for (let attempt = 0; attempt < 60; attempt++) {
    if (run(['exec', container, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres'], undefined, true).status === 0) {
      ready = true;
      break;
    }
    await setTimeout(500);
  }
  if (!ready) throw new Error('isolated Postgres readiness failed');

  const sql = text => run(['exec', '-i', container, 'psql', '-U', 'postgres', '-v', 'ON_ERROR_STOP=1', '-qAt'], text);
  const rows = text => {
    const result = sql(text);
    return result.stdout.trim().split(/\r?\n/).filter(Boolean);
  };

  currentCheck = 'base graph schema';
  sql(`DO $roles$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='anon') THEN CREATE ROLE anon NOLOGIN; END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='service_role') THEN CREATE ROLE service_role NOLOGIN; END IF;
    END $roles$;`);
  for (const file of ['graph-store.sql', 'graph-reader.sql', 'graph-runtime.sql', 'graph-aggregate.sql',
    'graph-search.sql', 'graph-search-index-queue.sql']) {
    sql(readFileSync(new URL('./' + file, import.meta.url), 'utf8'));
  }
  const generationMigration = readFileSync(new URL('./graph-search-source-generation.sql', import.meta.url), 'utf8');
  sql(generationMigration);
  sql(generationMigration);
  sql('GRANT nebula_graph_reader TO postgres WITH INHERIT FALSE, SET TRUE; GRANT nebula_graph_writer TO postgres WITH INHERIT FALSE, SET TRUE;');
  const extensions = rows("SELECT name FROM pg_available_extensions WHERE name IN ('pgroonga','vector') ORDER BY name;");
  if (extensions.join(',') !== 'pgroonga,vector') throw new Error('local PostgreSQL image lacks required extensions');

  currentCheck = 'private roles and minimal grants';
  const grants = rows(`SELECT has_table_privilege('nebula_graph_writer','nebula_graph.search_index_queue','INSERT,UPDATE,SELECT,DELETE'),
      has_table_privilege('nebula_graph_writer','nebula_graph.search_documents','INSERT,UPDATE,SELECT,DELETE'),
      has_table_privilege('nebula_graph_reader','nebula_graph.search_index_queue','SELECT'),
      has_table_privilege('service_role','nebula_graph.search_index_queue','SELECT'),
      has_table_privilege('service_role','nebula_graph.search_documents','SELECT');`);
  if (grants.length !== 1 || grants[0] !== 't|t|f|f|f') throw new Error('index queue or document grants are too broad or incomplete');

  currentCheck = 'source generation grants and rerunnable migration';
  const generationGrants = rows(`SELECT has_table_privilege('nebula_graph_writer','nebula_graph.search_source_generation','SELECT'),
      has_table_privilege('nebula_graph_writer','nebula_graph.search_source_generation','UPDATE'),
      has_table_privilege('nebula_graph_reader','nebula_graph.search_source_generation','SELECT'),
      has_table_privilege('service_role','nebula_graph.search_source_generation','SELECT'),
      has_function_privilege('nebula_graph_writer','nebula_graph.lock_search_source_generation(text)','EXECUTE'),
      has_function_privilege('nebula_graph_importer','nebula_graph.lock_search_source_generation(text)','EXECUTE'),
      has_function_privilege('nebula_graph_writer','nebula_graph.bump_search_source_generation()','EXECUTE'),
      (SELECT count(*) FROM pg_trigger WHERE tgname='graph_search_generation' AND NOT tgisinternal);`);
  if (generationGrants.length !== 1 || generationGrants[0] !== 't|f|f|f|t|f|f|5') {
    throw new Error('source generation grants or statement triggers are too broad or incomplete');
  }

  currentCheck = 'raw and ownerless relationship writes advance source generation once per statement';
  const generationBefore = Number(rows("SELECT generation FROM nebula_graph.search_source_generation WHERE owner_id='owner-mvp';")[0]);
  const generationA = record('base:generation-a', 'generation-a', 'idea');
  const generationB = record('base:generation-b', 'generation-b', 'idea');
  const generationSource = record('base:generation-source', 'generation-source', 'source');
  generationSource.properties.search_embedding_e5base = Array(1024).fill(0);
  const nodeChunkText = JSON.stringify(generationA) + JSON.stringify(generationB) + JSON.stringify(generationSource);
  sql(`INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records)
    VALUES ('nodes-9001','nodes',repeat('d',64),${Buffer.byteLength(nodeChunkText)},3),
      ('relationships-9001','relationships',repeat('e',64),1,1);
    SET ROLE nebula_graph_importer;
    INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line) VALUES
      (${quote(generationA.element_id)},'nodes-9001',${quote(JSON.stringify(generationA))}),
      (${quote(generationB.element_id)},'nodes-9001',${quote(JSON.stringify(generationB))}),
      (${quote(generationSource.element_id)},'nodes-9001',${quote(JSON.stringify(generationSource))});
    RESET ROLE;`);
  const ownerlessRelationship = {
    element_id: 'edge:generation-ownerless', record_type: 'relationship',
    start_node_element_id: generationA.element_id, end_node_element_id: generationB.element_id,
    type: 'SUPPORTS', properties: { id: 'generation-ownerless-edge' },
  };
  sql(`SET ROLE nebula_graph_importer;
    INSERT INTO nebula_graph.relationships(element_id,import_chunk_id,source_element_id,target_element_id,raw_line)
      VALUES ('edge:generation-ownerless','relationships-9001',${quote(generationA.element_id)},
        ${quote(generationB.element_id)},${quote(JSON.stringify(ownerlessRelationship))});
    RESET ROLE;`);
  const generationAfterRaw = Number(rows("SELECT generation FROM nebula_graph.search_source_generation WHERE owner_id='owner-mvp';")[0]);
  const acceptedOwnerlessRelationship = rows("SELECT count(*) FROM nebula_graph.relationships WHERE record->'properties'->>'owner_id' IS NULL;")[0];
  if (generationAfterRaw !== generationBefore + 2 || acceptedOwnerlessRelationship !== '1') {
    throw new Error('raw source or ownerless relationship mutation missed its generation bump');
  }
  currentCheck = 'index identity lookup avoids returning stored embedding vectors';
  const identityQuery = compile(queries.get('_INDEX_NODE_IDENTITY'), {
    owner_id: 'owner-mvp', node_id: 'generation-source',
  });
  const identity = rows(`SET ROLE nebula_graph_reader; ${identityQuery}; RESET ROLE;`);
  if (identity.length !== 1 || identity[0] !== 'base:generation-source|generation-source|owner-mvp|source'
      || identity.join('').includes('search_embedding_e5base')) {
    throw new Error('index identity query returned an invalid row or a large embedding payload');
  }
  const runtimeRelationship = {
    element_id: 'runtime:edge-generation', record_type: 'relationship',
    start_node_element_id: generationA.element_id, end_node_element_id: generationB.element_id,
    type: 'SUPPORTS', properties: { id: 'runtime-edge-generation', owner_id: 'owner-mvp' },
  };
  sql(`SET ROLE nebula_graph_writer;
    INSERT INTO nebula_graph.runtime_relationships(element_id,record)
      VALUES ('runtime:edge-generation',${quote(JSON.stringify(runtimeRelationship))}::jsonb);
    RESET ROLE;`);
  const generationAfterRuntimeEdge = Number(rows("SELECT generation FROM nebula_graph.search_source_generation WHERE owner_id='owner-mvp';")[0]);
  if (generationAfterRuntimeEdge !== generationAfterRaw + 1) {
    throw new Error('runtime relationship statement did not advance source generation once');
  }

  currentCheck = 'two-session source mutation waits for short finalization lock';
  const generationBeforeFence = Number(rows("SELECT generation FROM nebula_graph.search_source_generation WHERE owner_id='owner-mvp';")[0]);
  const fencedNode = record('base:generation-fenced', 'generation-fenced', 'idea');
  const fencedRaw = JSON.stringify(fencedNode);
  sql(`INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records)
    VALUES ('nodes-9002','nodes',repeat('f',64),${Buffer.byteLength(fencedRaw)},1);`);
  const holder = startPsqlSession(`BEGIN;
    SET ROLE nebula_graph_writer;
    SELECT nebula_graph.lock_search_source_generation('owner-mvp');
    SELECT 'generation-lock-held';
    SELECT pg_sleep(3);
    COMMIT;`, 'generation-lock-held');
  try {
    await Promise.race([holder.ready, setTimeout(5000).then(() => { throw new Error('generation row lock was not acquired'); })]);
    const blockedWrite = run(['exec', '-i', container, 'psql', '-U', 'postgres', '-v', 'ON_ERROR_STOP=1', '-qAt'],
      `BEGIN; SET ROLE nebula_graph_importer; SET LOCAL lock_timeout='300ms';
       INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line)
         VALUES (${quote(fencedNode.element_id)},'nodes-9002',${quote(fencedRaw)});
       COMMIT;`, true);
    if (blockedWrite.status === 0 || !/lock timeout/i.test(blockedWrite.stderr)) {
      throw new Error('concurrent source mutation was not fenced by the generation row lock');
    }
    const rolledBack = rows(`SELECT count(*) FROM nebula_graph.nodes WHERE element_id=${quote(fencedNode.element_id)};`)[0];
    if (rolledBack !== '0') throw new Error('timed-out concurrent source mutation was partially committed');
    const holderResult = await holder.done;
    if (holderResult.status !== 0) throw new Error('generation finalization lock holder failed');
    sql(`SET ROLE nebula_graph_importer;
      INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line)
        VALUES (${quote(fencedNode.element_id)},'nodes-9002',${quote(fencedRaw)});
      RESET ROLE;`);
    const generationAfterRetry = Number(rows("SELECT generation FROM nebula_graph.search_source_generation WHERE owner_id='owner-mvp';")[0]);
    if (generationAfterRetry !== generationBeforeFence + 1) {
      throw new Error('source mutation did not advance generation after finalization released its lock');
    }
  } finally {
    holder.kill();
  }

  currentCheck = 'source writes invalidate leases and remove stale/private text';
  const vector = '[' + Array(1024).fill('0').join(',') + ']';
  const source = record('runtime:index-source', 'index-source', 'source');
  sql(`SET ROLE nebula_graph_writer;
    INSERT INTO nebula_graph.runtime_nodes(element_id,record) VALUES (${quote(source.element_id)},${quote(JSON.stringify(source))}::jsonb);
    INSERT INTO nebula_graph.search_documents(owner_id,element_id,node_id,node_type,search_text,document_hash,
      egress_policy,is_current,deleted,model_id,embedding)
      VALUES ('owner-mvp','runtime:index-source','index-source','source','synthetic public source',repeat('a',64),
        'shareable',true,false,'@cf/baai/bge-m3',${quote(vector)}::nebula_search_extensions.vector);
    INSERT INTO nebula_graph.search_index_queue(owner_id,node_id,next_attempt_at)
      VALUES ('owner-mvp','aaa-unrelated-ready',clock_timestamp()-interval '1 second');
    RESET ROLE;`);
  const leaseToken = 'a'.repeat(32);
  const claimValues = { owner_id: 'owner-mvp', lease_token: leaseToken, limit: 1, lease_seconds: 300, max_attempts: 5, node_id: 'index-source' };
  const claim = compile(queries.get('_CLAIM_QUEUE'), claimValues);
  const claimed = rows(`BEGIN; SET ROLE nebula_graph_writer;
    SELECT pg_advisory_xact_lock(hashtextextended('nebula-write:owner-mvp',0));
    ${claim}; COMMIT;`);
  if (claimed.length !== 1 || !claimed[0].includes(`|index-source|${leaseToken}|1`)) {
    throw new Error('targeted claim did not select the requested source before the older unrelated queue item');
  }
  const unrelated = rows("SELECT status FROM nebula_graph.search_index_queue WHERE owner_id='owner-mvp' AND node_id='aaa-unrelated-ready';");
  if (unrelated.length !== 1 || unrelated[0] !== 'pending') {
    throw new Error('targeted claim leased an unrelated ready item');
  }
  sql("SET ROLE nebula_graph_writer; DELETE FROM nebula_graph.search_index_queue WHERE node_id='aaa-unrelated-ready'; RESET ROLE;");
  const replayClaim = compile(queries.get('_CLAIM_QUEUE'), {
    owner_id: 'owner-mvp', lease_token: 'b'.repeat(32), limit: 1, lease_seconds: 300,
    max_attempts: 5, node_id: 'index-source',
  });
  const leasedReplay = rows(`BEGIN; SET ROLE nebula_graph_writer;
    SELECT pg_advisory_xact_lock(hashtextextended('nebula-write:owner-mvp',0));
    ${replayClaim}; COMMIT;`);
  const liveLease = rows("SELECT status || '|' || lease_token || '|' || attempts::text FROM nebula_graph.search_index_queue WHERE node_id='index-source';");
  if (leasedReplay.length || liveLease[0] !== `leased|${leaseToken}|1`) {
    throw new Error('targeted replay reclaimed a live lease');
  }
  sql(`SET ROLE nebula_graph_writer;
    INSERT INTO nebula_graph.search_index_queue(owner_id,node_id,status,attempts,last_error_code)
      VALUES ('owner-mvp','terminal-target','failed',5,'ai_unavailable');
    RESET ROLE;`);
  const terminalClaim = compile(queries.get('_CLAIM_QUEUE'), {
    owner_id: 'owner-mvp', lease_token: 'c'.repeat(32), limit: 1, lease_seconds: 300,
    max_attempts: 5, node_id: 'terminal-target',
  });
  const terminalReplay = rows(`BEGIN; SET ROLE nebula_graph_writer;
    SELECT pg_advisory_xact_lock(hashtextextended('nebula-write:owner-mvp',0));
    ${terminalClaim}; COMMIT;`);
  const terminalState = rows("SELECT status || '|' || attempts::text || '|' || last_error_code FROM nebula_graph.search_index_queue WHERE node_id='terminal-target';");
  if (terminalReplay.length || terminalState[0] !== 'failed|5|ai_unavailable') {
    throw new Error('targeted replay reopened a terminal failed item');
  }
  sql("SET ROLE nebula_graph_writer; DELETE FROM nebula_graph.search_index_queue WHERE node_id='terminal-target'; RESET ROLE;");
  const privateSource = record('runtime:index-source', 'index-source', 'source', { egress: 'local_only' });
  sql(`SET ROLE nebula_graph_writer;
    INSERT INTO nebula_graph.aggregate_snapshots(element_id,snapshot_sequence,record)
      VALUES ('runtime:index-source',1,${quote(JSON.stringify(privateSource))}::jsonb);
    RESET ROLE;`);
  const fenced = rows(`SELECT status || '|' || coalesce(lease_token,'') || '|' || attempts::text
    FROM nebula_graph.search_index_queue WHERE owner_id='owner-mvp' AND node_id='index-source';`);
  const staleText = rows("SELECT count(*) FROM nebula_graph.search_documents WHERE owner_id='owner-mvp' AND node_id='index-source';");
  const liveOldLease = rows(`SET ROLE nebula_graph_writer;
    SELECT count(*) FROM nebula_graph.search_index_queue WHERE owner_id='owner-mvp' AND node_id='index-source'
      AND status='leased' AND lease_token=${quote(leaseToken)}; RESET ROLE;`);
  if (fenced.length !== 1 || fenced[0] !== 'pending||0' || staleText[0] !== '0' || liveOldLease[0] !== '0') {
    throw new Error('source visibility change failed to remove indexed text or fence stale work');
  }

  currentCheck = 'revision triggers queue the new node and remove superseded index';
  const parent = record('runtime:index-parent', 'index-parent', 'idea');
  const child = record('runtime:index-child', 'index-child', 'idea', { supersedes: 'index-parent' });
  sql(`SET ROLE nebula_graph_writer;
    INSERT INTO nebula_graph.runtime_nodes(element_id,record) VALUES
      (${quote(parent.element_id)},${quote(JSON.stringify(parent))}::jsonb);
    INSERT INTO nebula_graph.search_documents(owner_id,element_id,node_id,node_type,search_text,document_hash,
      egress_policy,is_current,deleted,model_id,embedding)
      VALUES ('owner-mvp','runtime:index-parent','index-parent','idea','stale parent text',repeat('b',64),
        'shareable',true,false,'@cf/baai/bge-m3',${quote(vector)}::nebula_search_extensions.vector);
    INSERT INTO nebula_graph.runtime_nodes(element_id,record) VALUES
      (${quote(child.element_id)},${quote(JSON.stringify(child))}::jsonb);
    RESET ROLE;`);
  const revisionQueue = rows(`SELECT string_agg(node_id || ':' || status,',' ORDER BY node_id)
    FROM nebula_graph.search_index_queue WHERE owner_id='owner-mvp' AND node_id IN ('index-parent','index-child');`);
  const parentDocs = rows("SELECT count(*) FROM nebula_graph.search_documents WHERE owner_id='owner-mvp' AND node_id='index-parent';");
  const sourceSurvives = rows("SELECT count(*) FROM nebula_graph.runtime_nodes WHERE element_id IN ('runtime:index-parent','runtime:index-child');");
  if (revisionQueue[0] !== 'index-child:pending,index-parent:pending' || parentDocs[0] !== '0' || sourceSurvives[0] !== '2') {
    throw new Error('revision enqueue removed source data or retained superseded search text');
  }

  currentCheck = 'archived shareable records are removed from the derived index';
  const archivedBase = record('runtime:index-archived', 'index-archived', 'source');
  const archivedSnapshot = record('runtime:index-archived', 'index-archived', 'source', { status: 'archived' });
  sql(`SET ROLE nebula_graph_writer;
    INSERT INTO nebula_graph.runtime_nodes(element_id,record)
      VALUES ('runtime:index-archived',${quote(JSON.stringify(archivedBase))}::jsonb);
    INSERT INTO nebula_graph.search_documents(owner_id,element_id,node_id,node_type,search_text,document_hash,
      egress_policy,is_current,deleted,model_id,embedding)
      VALUES ('owner-mvp','runtime:index-archived','index-archived','source','archived source text',repeat('c',64),
        'shareable',true,false,'@cf/baai/bge-m3',${quote(vector)}::nebula_search_extensions.vector);
    INSERT INTO nebula_graph.aggregate_snapshots(element_id,snapshot_sequence,record)
      VALUES ('runtime:index-archived',1,${quote(JSON.stringify(archivedSnapshot))}::jsonb);
    RESET ROLE;`);
  const archivedDocs = rows("SELECT count(*) FROM nebula_graph.search_documents WHERE owner_id='owner-mvp' AND node_id='index-archived';");
  if (archivedDocs[0] !== '0') throw new Error('archived projection remained in the search index');

  currentCheck = 'keyset backfill excludes private and internal job rows';
  const job = record('runtime:index-job', 'index-job', 'graph_job', { labels: ['FounderGraphJob'] });
  const privateIdea = record('runtime:index-private', 'index-private', 'idea', { egress: 'local_only' });
  sql(`SET ROLE nebula_graph_writer;
    INSERT INTO nebula_graph.runtime_nodes(element_id,record) VALUES
      (${quote(job.element_id)},${quote(JSON.stringify(job))}::jsonb),
      (${quote(privateIdea.element_id)},${quote(JSON.stringify(privateIdea))}::jsonb);
    RESET ROLE;`);
  for (const [index, identity] of ['index_A', 'index-a', 'index-aA', 'index-aa'].entries()) {
    const mixed = record(`runtime:index-mixed-${index}`, identity, 'idea');
    sql(`SET ROLE nebula_graph_writer;
      INSERT INTO nebula_graph.runtime_nodes(element_id,record)
        VALUES (${quote(mixed.element_id)},${quote(JSON.stringify(mixed))}::jsonb);
      RESET ROLE;`);
  }
  const backfill = compile(queries.get('_BACKFILL_PAGE'), {
    owner_id: 'owner-mvp', after_node_id: '', node_types: '{idea,source}', row_limit: 20,
  });
  const backfillRows = rows(`SET ROLE nebula_graph_writer; ${backfill}; RESET ROLE;`);
  if (backfillRows.includes('index-job') || backfillRows.includes('index-private') || !backfillRows.includes('index-child')) {
    throw new Error('keyset backfill included an internal/private row or omitted a shareable node');
  }
  if (JSON.stringify(backfillRows) !== JSON.stringify([...backfillRows].sort())) {
    throw new Error('backfill order differs from the ordinal cursor validation');
  }
  const afterMixed = compile(queries.get('_BACKFILL_PAGE'), {
    owner_id: 'owner-mvp', after_node_id: 'index-aA', node_types: '{idea,source}', row_limit: 20,
  });
  const remainingMixed = rows(`SET ROLE nebula_graph_writer; ${afterMixed}; RESET ROLE;`);
  if (JSON.stringify(remainingMixed) !== JSON.stringify(backfillRows.filter(id => id > 'index-aA'))) {
    throw new Error('backfill cursor uses a different collation than its ordering');
  }
  const enqueue = compile(queries.get('_BACKFILL_ENQUEUE'), {
    owner_id: 'owner-mvp', node_ids: `{${backfillRows.join(',')}}`,
  });
  sql(`SET ROLE nebula_graph_writer; ${enqueue}; RESET ROLE;`);

  currentCheck = 'bounded lease query and safe role boundary compile';
  const expire = compile(queries.get('_EXPIRE_EXHAUSTED'), { owner_id: 'owner-mvp', max_attempts: 5 });
  const reaped = rows(`SET ROLE nebula_graph_writer; ${expire}; RESET ROLE;`);
  if (reaped.length) throw new Error('unexpected exhausted lease in synthetic fixture');

  currentCheck = 'finite retry ceiling and stable errors';
  sql(`SET ROLE nebula_graph_writer;
    DELETE FROM nebula_graph.search_index_queue;
    INSERT INTO nebula_graph.search_index_queue(owner_id,node_id) VALUES ('owner-mvp','retry-test');
    RESET ROLE;`);
  for (let attempt = 1; attempt <= 5; attempt++) {
    const token = String(attempt).repeat(32);
    const attemptClaim = compile(queries.get('_CLAIM_QUEUE'), {
      owner_id: 'owner-mvp', lease_token: token, limit: 1, lease_seconds: 300, max_attempts: 5, node_id: null,
    });
    const attemptRows = rows(`BEGIN; SET ROLE nebula_graph_writer;
      SELECT pg_advisory_xact_lock(hashtextextended('nebula-write:owner-mvp',0));
      ${attemptClaim}; COMMIT;`);
    if (attemptRows.length !== 1 || !attemptRows[0].includes(`|retry-test|${token}|${attempt}`)) {
      throw new Error('retry item could not be leased within the attempt bound');
    }
    const fail = compile(queries.get('_FAIL_QUEUE'), {
      owner_id: 'owner-mvp', node_id: 'retry-test', lease_token: token,
      error_code: 'ai_unavailable', max_attempts: 5,
    });
    sql(`BEGIN; SET ROLE nebula_graph_writer;
      SELECT pg_advisory_xact_lock(hashtextextended('nebula-write:owner-mvp',0));
      ${fail};
      UPDATE nebula_graph.search_index_queue SET next_attempt_at=clock_timestamp()-interval '1 second'
        WHERE owner_id='owner-mvp' AND node_id='retry-test' AND status='pending';
      COMMIT;`);
  }
  const exhausted = rows("SELECT status || '|' || attempts::text || '|' || last_error_code FROM nebula_graph.search_index_queue WHERE owner_id='owner-mvp' AND node_id='retry-test';");
  if (exhausted.length !== 1 || exhausted[0] !== 'failed|5|ai_unavailable') {
    throw new Error('retry count or safe terminal error code was not bounded');
  }
  currentCheck = 'last-attempt source change cannot leave an unclaimable pending item';
  const changedToken = 'f'.repeat(32);
  sql(`SET ROLE nebula_graph_writer;
    INSERT INTO nebula_graph.search_index_queue(owner_id,node_id,status,attempts,lease_token,lease_until)
      VALUES ('owner-mvp','changing-test','leased',5,${quote(changedToken)},clock_timestamp()+interval '5 minutes');
    RESET ROLE;`);
  const sourceChanged = compile(queries.get('_REQUEUE_CHANGED'), {
    owner_id: 'owner-mvp', node_id: 'changing-test', lease_token: changedToken, max_attempts: 5,
  });
  sql(`SET ROLE nebula_graph_writer; ${sourceChanged}; RESET ROLE;`);
  const changedState = rows("SELECT status || '|' || attempts::text || '|' || last_error_code FROM nebula_graph.search_index_queue WHERE node_id='changing-test';");
  if (changedState.length !== 1 || changedState[0] !== 'failed|5|source_changed') {
    throw new Error('last-attempt source change remained pending');
  }
  const queueVisible = run(['exec', '-i', container, 'psql', '-U', 'postgres', '-v', 'ON_ERROR_STOP=1', '-qAt'],
    'SET ROLE nebula_graph_reader; SELECT count(*) FROM nebula_graph.search_index_queue; RESET ROLE;', true);
  if (queueVisible.status === 0) throw new Error('reader role unexpectedly retained queue access');

  console.log('Postgres search index queue: PASS (PG17 triggers, supersede cleanup, keyset backfill, lease fencing, grants)');
} catch {
  console.error('Postgres search index queue: FAIL (' + currentCheck + ')');
  if (lastDatabaseError) console.error(lastDatabaseError);
  process.exitCode = 1;
} finally {
  if (started) run(['stop', container], undefined, true);
}
