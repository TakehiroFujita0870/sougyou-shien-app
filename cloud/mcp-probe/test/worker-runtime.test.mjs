import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { Miniflare, Log, LogLevel, convertV4MiniflareOptions } from 'miniflare';

const config = JSON.parse(await readFile(new URL('../wrangler.jsonc', import.meta.url), 'utf8'));
async function requestMode(flags) {
  const runtime = new Miniflare(convertV4MiniflareOptions({ log: new Log(LogLevel.NONE), workers: [{
    name: 'redirect-regression', modules: true, compatibilityDate: config.compatibility_date,
    compatibilityFlags: flags,
    script: `export default {fetch() {
      try { return new Response(new Request('https://example.com', {redirect:'error'}).redirect); }
      catch { return new Response('unsupported', {status:400}); }
    }}`, }],
  }));
  try { const response = await runtime.dispatchFetch('http://localhost');
    return { status: response.status, body: await response.text() };
  } finally { await runtime.dispose(); }
}

test('actual Workers runtime rejects the original configuration and accepts the deployed fix', async () => {
  assert.deepEqual(await requestMode(config.compatibility_flags.filter(x => x !== 'fetch_redirect_error')),
    { status: 400, body: 'unsupported' });
  assert.deepEqual(await requestMode(config.compatibility_flags), { status: 200, body: 'error' });
});

test('domain MCP JSON schemas validate in the deployed Workers runtime without dynamic code generation', async () => {
  const bundle = await build({
    stdin: {
      contents: `import { fromJsonSchema } from '@modelcontextprotocol/server';
        const schema = fromJsonSchema({type:'object',properties:{name:{type:'string',minLength:1},revision:{type:'integer',minimum:1}},required:['name'],additionalProperties:false});
        export default { async fetch() {
          const validate = schema['~standard'].validate;
          const valid = await validate({name:'synthetic',revision:2});
          const missing = await validate({revision:2});
          const wrongType = await validate({name:42});
          const extra = await validate({name:'synthetic',private:'blocked'});
          return Response.json({valid:!valid.issues,missing:!!missing.issues,wrongType:!!wrongType.issues,extra:!!extra.issues});
        }};`,
      resolveDir: fileURLToPath(new URL('..', import.meta.url)), sourcefile: 'schema-runtime-test.mjs',
    },
    bundle: true, write: false, format: 'esm', platform: 'browser', target: 'es2022',
    conditions: ['workerd', 'worker', 'browser'], external: ['cloudflare:*', 'node:*'],
  });
  const runtime = new Miniflare(convertV4MiniflareOptions({ log: new Log(LogLevel.NONE), workers: [{
    name: 'domain-schema-runtime', modules: true, compatibilityDate: config.compatibility_date,
    compatibilityFlags: config.compatibility_flags, script: bundle.outputFiles[0].text,
  }] }));
  try {
    const response = await runtime.dispatchFetch('http://localhost');
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), {valid:true,missing:true,wrongType:true,extra:true});
  } finally { await runtime.dispose(); }
});
