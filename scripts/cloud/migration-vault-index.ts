import postgres from 'npm:postgres@3.4.8';
import { SUPABASE_CA } from './ca.mjs';
import { handleVault } from './handler.mjs';
import config from './config.json' with { type: 'json' };

Deno.serve((request: Request) => handleVault(request, config, async (action: string, expected: { id: string; sha256: string; bytes: number }, body?: Uint8Array) => {
  const url = Deno.env.get('SUPABASE_DB_URL');
  if (!url) throw new Error('configuration');
  const sql = postgres(url, { max: 1, prepare: false,
    ssl: { ca: SUPABASE_CA, rejectUnauthorized: true }, connect_timeout: 8, idle_timeout: 1 });
  try {
    return await sql.begin(async transaction => {
      await transaction`set local role nebula_migration_vault`;
      await transaction`set local statement_timeout = '15s'`;
      if (action === 'save') await transaction`insert into nebula_migration.artifacts
        (id,content_hash,bytes,ciphertext) values (${expected.id},${expected.sha256},${expected.bytes},${body!})
        on conflict (id) do nothing`;
      const [row] = await transaction`select ciphertext from nebula_migration.artifacts
        where id=${expected.id} and content_hash=${expected.sha256} and bytes=${expected.bytes}`;
      if (action === 'save' && !row) throw new Error('conflict');
      return row?.ciphertext;
    });
  } finally { await sql.end({ timeout: 1 }); }
}));
