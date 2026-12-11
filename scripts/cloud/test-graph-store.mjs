import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { setTimeout } from 'node:timers/promises';

const docker = process.env.NEBULA_DOCKER_CLI || 'docker';
const container = `nebula-graph-contract-${process.pid}`;
function run(args, input, allowFailure = false) {
  const result = spawnSync(docker, args, { input, encoding: 'utf8', windowsHide: true });
  if (!allowFailure && result.status !== 0) throw new Error('isolated SQL contract command failed');
  return result.status;
}
let started = false;
try {
  run(['run', '--rm', '-d', '--name', container, '--label', 'nebula.purpose=isolated-graph-contract',
    '--network', 'none', '--hostname', 'localhost', '-e', 'POSTGRES_HOST_AUTH_METHOD=trust', 'postgres:17-alpine']);
  started = true;
  let ready = false;
  for (let attempt = 0; attempt < 60; attempt++) {
    if (run(['exec', container, 'pg_isready', '-h', '127.0.0.1', '-U', 'postgres'], undefined, true) === 0) { ready = true; break; }
    await setTimeout(500);
  }
  if (!ready) throw new Error('isolated SQL readiness failed');
  const sql = text => run(['exec', '-i', container, 'psql', '-U', 'postgres', '-v', 'ON_ERROR_STOP=1', '-q'], text);
  sql('create role anon nologin; create role authenticated nologin; create role service_role nologin bypassrls; alter default privileges grant usage on schemas to service_role; alter default privileges grant all on tables to service_role; alter default privileges grant execute on functions to service_role;');
  sql(readFileSync(new URL('./graph-store.sql', import.meta.url)));
  sql(readFileSync(new URL('./graph-store.test.sql', import.meta.url)));
  for (const file of ['graph-reader.sql', 'graph-runtime.sql', 'graph-runtime.test.sql',
    'graph-aggregate.sql', 'graph-runtime-integrity.sql', 'graph-aggregate.test.sql', 'graph-runtime-integrity.test.sql']) {
    sql(readFileSync(new URL('./' + file, import.meta.url)));
  }
  console.log('Isolated PostgreSQL graph contracts: PASS');
} catch { console.error('Isolated PostgreSQL graph contracts: FAIL (no input details logged)'); process.exitCode = 1; }
finally { if (started) run(['stop', container], undefined, true); }
