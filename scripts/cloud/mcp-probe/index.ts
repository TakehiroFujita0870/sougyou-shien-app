import postgres from 'npm:postgres@3.4.8';
import { handleProbe, syntheticBody } from './handler.mjs';
import { SUPABASE_CA } from './ca.mjs';

const owner = '00000000-0000-4000-8000-000000000011';
Deno.serve((request: Request) => handleProbe(request, {
  store: async (action: string, nonce: string) => {
    const databaseUrl = Deno.env.get('SUPABASE_DB_URL');
    if (!databaseUrl) throw new Error('configuration');
    const sql = postgres(databaseUrl, { max: 1, prepare: false,
      ssl: { ca: SUPABASE_CA, rejectUnauthorized: true },
      connect_timeout: 8, idle_timeout: 1 });
    try {
      return await sql.begin(async (transaction) => {
        await transaction`set local role nebula_mcp_probe`;
        await transaction`set local statement_timeout = '8s'`;
        const id = `mcp-probe-${nonce}`;
        if (action === 'save') {
          // Same owner lock as write_node: concurrent distinct requests cannot evade the cap.
          await transaction`select pg_catalog.pg_advisory_xact_lock(
            pg_catalog.hashtextextended(${owner}::text, 0))`;
          const [capacity] = await transaction`select count(*)::integer as total,
            coalesce(bool_or(id=${id}),false) as exists from nebula_feasibility.nodes`;
          if (capacity.total >= 50 && !capacity.exists) throw new Error('probe capacity');
          await transaction`select nebula_feasibility.write_node(
            ${owner}::uuid, ${id}, 'Source', ${syntheticBody(nonce)}, true, 0, ${id})`;
        }
        const rows = await transaction`select n.id, n.current_revision as revision, v.markdown
          from nebula_feasibility.nodes n join nebula_feasibility.versions v
          on (n.owner_id,n.id,n.current_revision)=(v.owner_id,v.node_id,v.revision)
          where n.owner_id=${owner}::uuid and n.id=${id} and n.shareable and not n.deleted`;
        return rows.length ? { found: true, record: rows[0] } : { found: false };
      });
    } finally { await sql.end({ timeout: 1 }); }
  },
}));
