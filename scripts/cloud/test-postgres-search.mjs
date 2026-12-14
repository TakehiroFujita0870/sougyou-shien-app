import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { setTimeout } from 'node:timers/promises';

const docker = process.env.NEBULA_DOCKER_CLI || 'docker';
const container = 'nebula-postgres-search-' + process.pid;
const image = 'public.ecr.aws/supabase/postgres:17.12.0.002';
const searchSource = readFileSync(new URL('../../backend/nebula/founder_graph_postgres_search.py', import.meta.url), 'utf8');
const fetchSource = readFileSync(new URL('../../backend/nebula/founder_graph_postgres_mcp_read.py', import.meta.url), 'utf8');
const wanted = new Set([
  '_SEARCH_CANDIDATES', '_EXACT_TITLE_CANDIDATES', '_READ_NODE_ROWS', '_READ_NODE_FAMILIES',
  '_READ_ASSERTION_FAMILIES', '_READ_NEIGHBORHOOD_EDGES', '_FETCH_FAMILY',
  '_FETCH_MANY_TARGETS',
]);
const queries = new Map([...(searchSource + '\n' + fetchSource).matchAll(/^([_A-Z]+)\s*=\s*"""([\s\S]*?)"""/gm)]
  .filter(([, name]) => wanted.has(name)).map(([, name, sql]) => [name, sql]));
let started = false;
let currentCheck = 'setup';
let lastDatabaseError = '';

function run(args, input, allowFailure = false) {
  const result = spawnSync(docker, args, { input, encoding: 'utf8', windowsHide: true });
  if (!allowFailure && result.status !== 0) {
    lastDatabaseError = result.stderr.trim().slice(-1200);
    throw new Error('isolated Postgres search command failed');
  }
  return result;
}

function quote(value) {
  return "'" + value.replaceAll("'", "''") + "'";
}

try {
  if (queries.size !== wanted.size || [...wanted].some(name => !queries.has(name))) {
    throw new Error('expected search query constants were not found');
  }
  run(['run', '--rm', '-d', '--name', container, '--label', 'nebula.purpose=postgres-search-compile',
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
  const readRows = text => {
    const result = sql(text);
    if (result.status !== 0) throw new Error('isolated Postgres query failed');
    return result.stdout.trim().split(/\r?\n/).filter(Boolean);
  };

  currentCheck = 'roles and runtime schema';
  sql(`DO $roles$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='anon') THEN CREATE ROLE anon NOLOGIN; END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='authenticated') THEN CREATE ROLE authenticated NOLOGIN; END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='service_role') THEN CREATE ROLE service_role NOLOGIN; END IF;
    END $roles$;`);
  for (const file of ['graph-store.sql', 'graph-reader.sql', 'graph-runtime.sql', 'graph-aggregate.sql']) {
    sql(readFileSync(new URL('./' + file, import.meta.url), 'utf8'));
  }
  sql('GRANT nebula_graph_reader TO postgres WITH INHERIT FALSE, SET TRUE;');
  const available = readRows("SELECT name FROM pg_available_extensions WHERE name IN ('pgroonga','vector') ORDER BY name;");
  if (available.join(',') !== 'pgroonga,vector') {
    throw new Error('local PostgreSQL image lacks the production PGroonga/vector extensions');
  }
  currentCheck = 'search index DDL';
  sql(readFileSync(new URL('./graph-search.sql', import.meta.url), 'utf8'));

  currentCheck = 'synthetic archive and index rows';
  const nodes = [
    ['archive:search-seed', 'search-seed', 'owner-mvp', 'Founder seed idea'],
    ['archive:search-neighbor', 'search-neighbor', 'owner-mvp', 'Related network idea'],
    ['archive:search-foreign', 'search-foreign', 'other-owner', 'Founder seed foreign'],
  ];
  const nodeRecord = ([elementId, id, ownerId, title]) => {
    const payload = {
      id, owner_id: ownerId, node_type: 'idea', title, summary: '', description: '',
      source_text: '', tags: [], status: 'active', egress_policy: 'shareable', revision: 0,
      supersedes_id: null,
    };
    const properties = {
      id, owner_id: ownerId, node_type: 'idea', status: 'active', revision: 0,
      egress_policy: 'shareable', payload_json: JSON.stringify(payload),
    };
    return { elementId, id, ownerId, title, properties, record: {
      element_id: elementId, record_type: 'node', labels: ['Idea'], properties,
    }};
  };
  const records = nodes.map(nodeRecord);
  const chunks = [
    "('nodes-990001','nodes',repeat('9',64),1,3,false)",
    "('relationships-990001','relationships',repeat('8',64),1,2,false)",
  ];
  sql(`INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records,applied) VALUES ${chunks.join(',')};`);
  const nodeValues = records.map(item => `(${quote(item.elementId)},'nodes-990001',${quote(JSON.stringify(item.record))})`);
  sql(`INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line) VALUES ${nodeValues.join(',')};`);

  const edge = (edgeId, source, target, type) => ({
    element_id: edgeId, record_type: 'relationship', type,
    start_node_element_id: source.elementId, end_node_element_id: target.elementId,
    properties: { id: edgeId, owner_id: source.ownerId, status: 'proposed', confidence: 0.8,
      evidence_ids_json: '[]', expires_at: null },
  });
  const edges = [
    edge('archive:edge:seed-neighbor', records[0], records[1], 'DERIVED_FROM'),
    edge('archive:edge:seed-foreign', records[0], records[2], 'DERIVED_FROM'),
  ];
  const edgeValues = edges.map((record, index) =>
    `(${quote(record.element_id)},'relationships-990001',${quote(record.start_node_element_id)},` +
    `${quote(record.end_node_element_id)},${quote(JSON.stringify(record))})`);
  sql(`INSERT INTO nebula_graph.relationships(element_id,import_chunk_id,source_element_id,target_element_id,raw_line) VALUES ${edgeValues.join(',')};`);

  const vector = '[' + Array(1024).fill('0').join(',') + ']';
  const docs = records.map((item, index) => {
    const text = item.title;
    const hash = createHash('sha256').update(text, 'utf8').digest('hex');
    const model = '@cf/baai/bge-m3';
    return `(${quote(item.ownerId)},${quote(item.elementId)},${quote(item.id)},'idea',${quote(text)},` +
      `${quote(hash)},'shareable',true,false,${quote(model)},${quote(vector)}::nebula_search_extensions.vector`;
  });
  sql(`INSERT INTO nebula_graph.search_documents(owner_id,element_id,node_id,node_type,search_text,document_hash,` +
      `egress_policy,is_current,deleted,model_id,embedding) VALUES ${docs.map(row => row + ')').join(',')};`);

  currentCheck = 'migration grants search reader privileges';
  const ownerCandidates = readRows(`SET ROLE nebula_graph_reader;
    SELECT owner_id || '|' || node_id || '|' || coalesce(keyword_rank::text,'')
    FROM nebula_graph.search_candidates('owner-mvp','"Founder" OR "seed"',
      ${quote(vector)}::nebula_search_extensions.vector);`);
  if (ownerCandidates.length !== 2 || ownerCandidates.some(row => row.startsWith('other-owner|'))
      || !ownerCandidates.some(row => row.startsWith('owner-mvp|search-seed|1'))) {
    throw new Error('hybrid search did not return bounded owner-scoped lexical/vector candidates');
  }
  const access = readRows(`SELECT has_table_privilege('service_role','nebula_graph.search_documents','SELECT'),
    has_function_privilege('service_role','nebula_graph.search_candidates(text,text,nebula_search_extensions.vector)','EXECUTE');`);
  if (access.length !== 1 || access[0] !== 'f|f') throw new Error('public service role retained search access');

  currentCheck = 'Japanese lexical query';
  const japaneseText = '福島で起業するアイデア';
  const japaneseHash = createHash('sha256').update(japaneseText, 'utf8').digest('hex');
  sql(`INSERT INTO nebula_graph.search_documents(owner_id,element_id,node_id,node_type,search_text,document_hash,` +
      `egress_policy,is_current,deleted,model_id,embedding) VALUES (` +
      `'owner-mvp','archive:search-japanese','search-japanese','idea',${quote(japaneseText)},${quote(japaneseHash)},` +
      `'shareable',true,false,'@cf/baai/bge-m3',${quote(vector)}::nebula_search_extensions.vector);`);
  const japaneseCandidates = readRows(`SET ROLE nebula_graph_reader;
    SELECT node_id || '|' || coalesce(keyword_rank::text,'')
    FROM nebula_graph.search_candidates('owner-mvp','"福島で起業"',
      ${quote(vector)}::nebula_search_extensions.vector);`);
  if (!japaneseCandidates.includes('search-japanese|1')) {
    throw new Error('natural Japanese lexical query did not find its matching document');
  }

  currentCheck = 'parameterized reader queries';
  const parameters = {
    owner_id: "'owner-mvp'",
    query: "'\"synthetic\"'",
    embedding: quote(vector),
    node_ids: "ARRAY['search-seed']::text[]",
    family_ids: 'ARRAY[]::text[]',
    edge_types: "ARRAY['DERIVED_FROM']::text[]",
    max_depth: '128',
    target_limit: '2',
    seed_limit: '8',
    candidate_limit: '51',
    row_limit: '2001',
    node_id: "'search-seed'",
    title: "'Synthetic title'",
  };
  for (const [name, raw] of queries) {
    currentCheck = name;
    let compiled = raw;
    for (const [key, value] of Object.entries(parameters)) compiled = compiled.replaceAll('%(' + key + ')s', value);
    if (/%\([a-z_]+\)s/.test(compiled)) throw new Error('unknown bound parameter in ' + name);
    readRows(`SET ROLE nebula_graph_reader; SELECT count(*) FROM (${compiled}) AS search_query_check; RESET ROLE;`);
  }
  currentCheck = 'overlapping revision families';
  const sibling = nodeRecord(['archive:search-v2','search-v2','owner-mvp','Revised idea']);
  sibling.properties.supersedes_id = 'search-seed';
  sql(`INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line)
    VALUES(${quote(sibling.elementId)},'nodes-990001',${quote(JSON.stringify(sibling.record))});`);
  let family = queries.get('_READ_NODE_FAMILIES');
  for (const [key, value] of Object.entries({...parameters, node_ids: "ARRAY['search-seed','search-v2','search-seed']::text[]"})) {
    family = family.replaceAll('%(' + key + ')s', value);
  }
  const members = readRows(`SET ROLE nebula_graph_reader; SELECT element_id FROM (${family}) f ORDER BY element_id;`);
  if (members.join(',') !== 'archive:search-seed,archive:search-v2') {
    throw new Error('overlapping seeds must return each family member once');
  }
  const graphRows = readRows(`SET ROLE nebula_graph_reader;
    SELECT count(*) || '|' || string_agg(r.element_id, ',' ORDER BY r.element_id)
    FROM nebula_graph.read_relationships r
    JOIN nebula_graph.read_nodes s ON s.element_id=r.source_element_id
    JOIN nebula_graph.read_nodes t ON t.element_id=r.target_element_id
    WHERE s.record->'properties'->>'owner_id'='owner-mvp'
      AND t.record->'properties'->>'owner_id'='owner-mvp'
      AND (s.record->'properties'->>'id'='search-seed' OR t.record->'properties'->>'id'='search-seed');`);
  if (graphRows.length !== 1 || graphRows[0] !== '1|archive:edge:seed-neighbor') {
    throw new Error('owner and cross-owner relationship filtering failed');
  }
  console.log(`Postgres search SQL: PASS (${wanted.size} parameterized queries; pg17 PGroonga/vector; owner-only hybrid fixture)`);
} catch {
  console.error('Postgres search SQL: FAIL (' + currentCheck + ')');
  if (lastDatabaseError) console.error(lastDatabaseError);
  process.exitCode = 1;
} finally {
  if (started) run(['stop', container], undefined, true);
}
