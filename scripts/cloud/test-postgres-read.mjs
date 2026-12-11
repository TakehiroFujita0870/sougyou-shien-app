import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { setTimeout } from 'node:timers/promises';

const docker = process.env.NEBULA_DOCKER_CLI || 'docker';
const container = 'nebula-postgres-read-' + process.pid;
const source = readFileSync(new URL('../../backend/nebula/founder_graph_postgres_read.py', import.meta.url), 'utf8');
const statusSource = readFileSync(new URL('../../backend/nebula/founder_graph_postgres_status.py', import.meta.url), 'utf8');
const wanted = new Set(['_HOME', '_BRIEFS', '_GRAPH_NODES', '_GRAPH_EDGES', '_CITATIONS', '_FACET_NODES', '_ACTIVE_EVIDENCE', 'OVERVIEW_SQL', 'JOB_COUNTS_SQL']);
const queries = new Map([...(source + '\n' + statusSource).matchAll(/^([_A-Z]+)\s*=\s*"""([\s\S]*?)"""/gm)]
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
  sql('CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN; CREATE ROLE service_role NOLOGIN;');
  sql(readFileSync(new URL('./graph-store.sql', import.meta.url), 'utf8'));
  sql(readFileSync(new URL('./graph-reader.sql', import.meta.url), 'utf8'));
  sql(readFileSync(new URL('./graph-runtime.sql', import.meta.url), 'utf8'));
  sql(readFileSync(new URL('./graph-runtime.test.sql', import.meta.url), 'utf8'));
  const values = {
    owner_id: "'owner-mvp'",
    node_types: 'ARRAY[]::text[]',
    visible_kinds: 'ARRAY[]::text[]',
    ids: 'ARRAY[]::text[]',
    evidence_ids: 'ARRAY[]::text[]',
    non_current: 'ARRAY[]::text[]',
  };
  for (const [name, raw] of queries) {
    currentQuery = name;
    let compiled = raw;
    for (const [key, value] of Object.entries(values)) compiled = compiled.replaceAll('%(' + key + ')s', value);
    if (/%\([a-z_]+\)s/.test(compiled)) throw new Error('unknown bound parameter in ' + name);
    sql('SET ROLE nebula_graph_reader;\nSELECT count(*) FROM (\n' + compiled + '\n) AS read_query_compile_check;');
  }
  console.log('Postgres read SQL compile: PASS (' + wanted.size + ' queries)');
} catch {
  console.error('Postgres read SQL compile: FAIL (' + currentQuery + ')');
  process.exitCode = 1;
} finally {
  if (started) run(['stop', container], undefined, true);
}
