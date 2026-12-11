import postgres from 'npm:postgres@3.4.8';
import { SUPABASE_CA } from './ca.mjs';
import { handleVault } from './handler.mjs';
import config from './config.json' with { type: 'json' };

Deno.serve((request: Request) => handleVault(request, config, async (action: string, chunk: { id: string; kind: string }, body?: Uint8Array) => {
  const url = Deno.env.get('SUPABASE_DB_URL'); if (!url) throw new Error('configuration');
  const sql = postgres(url, { max: 1, prepare: false, ssl: { ca: SUPABASE_CA, rejectUnauthorized: true },
    connect_timeout: 8, idle_timeout: 1 });
  try {
    return await sql.begin(async transaction => {
      await transaction`set local role nebula_graph_importer`;
      await transaction`set local statement_timeout='15s'`;
      if (action === 'save') {
        await transaction`select nebula_graph.import_chunk(${chunk.id},${new TextDecoder('utf-8', { fatal: true }).decode(body)})`;
        return null;
      }
      let rows;
      if (chunk.kind === 'nodes') rows = await transaction`select raw_line from nebula_graph.nodes where import_chunk_id=${chunk.id} order by element_id collate "C"`;
      else if (chunk.kind === 'relationships') rows = await transaction`select raw_line from nebula_graph.relationships where import_chunk_id=${chunk.id} order by element_id collate "C"`;
      else rows = await transaction`select raw_line from nebula_graph.schema_definitions where import_chunk_id=${chunk.id} order by name collate "C"`;
      return new TextEncoder().encode(rows.map(row => row.raw_line).join('\n') + (rows.length ? '\n' : ''));
    });
  } finally { await sql.end({ timeout: 1 }); }
}));
