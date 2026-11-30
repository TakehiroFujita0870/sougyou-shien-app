// M-0 only: synthetic fixture, official Cloudflare API, no production records.
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs';
import { resolve, join } from 'node:path';

const fixture = JSON.parse(readFileSync(new URL('./fixture.json', import.meta.url), 'utf8'));
const owner = '00000000-0000-4000-8000-000000000011';
const other = '00000000-0000-4000-8000-000000000012';
const embeddingModel = '@cf/baai/bge-m3';
const rerankerModel = '@cf/baai/bge-reranker-base';
const account = process.env.NEBULA_CF_ACCOUNT;
const sqlText = value => "'" + value.replaceAll("'", "''") + "'";
const vector = values => {
  if (!Array.isArray(values) || values.length !== 1024 || !values.every(Number.isFinite)) {
    throw new Error('Invalid embedding dimensions or values');
  }
  return sqlText('[' + values.map(x => x.toFixed(8)).join(',') + ']') + '::nebula_search_extensions.vector';
};
async function inference(model, body) {
  if (!process.env.NEBULA_CF_TOKEN || !/^[a-f0-9]{32}$/.test(account ?? '')) throw new Error('Cloudflare authentication unavailable');
  const response = await fetch(`https://api.cloudflare.com/client/v4/accounts/${account}/ai/run/${model}`, {
    method: 'POST', signal: AbortSignal.timeout(90000),
    headers: { Authorization: `Bearer ${process.env.NEBULA_CF_TOKEN}`, 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (!response.ok) throw new Error(`Cloudflare inference failed: HTTP ${response.status}`);
  const result = await response.json();
  if (!result.success) throw new Error('Cloudflare inference rejected the request');
  return result.result;
}
function checkFixture() {
  const ids = [...fixture.cases, ...fixture.distractors].map(x => x.id);
  if (fixture.cases.length !== 20 || new Set(ids).size !== ids.length) throw new Error('Invalid fixed fixture');
}
function lexicalQuery(text) {
  const stop = new Set(['したい','する','ため','こと','よう','できる','ない','もの','という','たい']);
  const terms = [...new Intl.Segmenter('ja', { granularity: 'word' }).segment(text)]
    .filter(x => x.isWordLike && x.segment.length >= 2 && !stop.has(x.segment)
      && /^[\p{L}\p{N}]+$/u.test(x.segment)).map(x => x.segment);
  if (!terms.length) throw new Error('No lexical terms derived from query');
  return [...new Set(terms)].map(x => '"' + x + '"').join(' OR ');
}
async function prepare(directory) {
  checkFixture();
  mkdirSync(directory);
  const docs = [...fixture.cases, ...fixture.distractors];
  const texts = [...docs.map(x => x.text), ...fixture.cases.map(x => x.query)];
  const embedded = await inference(embeddingModel, { text: texts });
  if (!Array.isArray(embedded.data) || embedded.data.length !== texts.length) throw new Error('Incomplete embeddings');
  const rows = docs.map((doc, index) => ({
    owner, id: doc.id, body: doc.text, shareable: true, deleted: false, current: true,
    embedding: embedded.data[index],
  }));
  // These traps have the exact expected body and vector: visibility must filter
  // them before ranking, rather than relying on low semantic similarity.
  for (const flag of ['other-owner', 'private', 'deleted', 'old-version']) {
    rows.push({ ...rows[0], id: flag, owner: flag === 'other-owner' ? other : owner,
      shareable: flag !== 'private', deleted: flag === 'deleted', current: flag !== 'old-version' });
  }
  for (const [index, row] of rows.entries()) {
    const values = [sqlText(row.owner), sqlText(row.id), sqlText(row.body),
      row.shareable, row.deleted, row.current, sqlText(embeddingModel), vector(row.embedding)];
    writeFileSync(join(directory, `seed-${index}.sql`),
      `insert into nebula_feasibility.search_documents values (${values.join(',')});`, 'utf8');
  }
  for (const [index, item] of fixture.cases.entries()) {
    writeFileSync(join(directory, `query-${index}.sql`),
      `select ${sqlText(item.id)} as case_id,c.* from nebula_feasibility.search_candidates(${sqlText(owner)},${sqlText(lexicalQuery(item.query))},${vector(embedded.data[docs.length + index])}) c;`, 'utf8');
  }
  writeFileSync(join(directory, 'keywords.sql'), 'select jsonb_build_object(' + fixture.cases.flatMap(item => [
    sqlText(item.id), `(select count(*) from nebula_feasibility.search_documents where owner_id=${sqlText(owner)} and id=${sqlText(item.id)} and body operator(nebula_search_extensions.&@~) ${sqlText(item.keyword)})`,
  ]).join(',') + ') as keyword_matches;', 'utf8');
  console.log(JSON.stringify({ phase: 'prepared', documents: rows.length, queries: fixture.cases.length,
    embedding_model: embeddingModel, output: directory }));
}
async function evaluate(directory) {
  checkFixture();
  const candidates = JSON.parse(readFileSync(join(directory, 'candidates.json'), 'utf8'));
  if (!Array.isArray(candidates) || candidates.length !== 20) throw new Error('Incomplete database results');
  const reports = [];
  const keywords = JSON.parse(readFileSync(join(directory, 'keywords.json'), 'utf8'));
  if (fixture.cases.some(x => keywords[x.id] !== 1)) throw new Error('Japanese keyword smoke failed');
  const allowed = new Set([...fixture.cases, ...fixture.distractors].map(x => x.id));
  for (const [index, item] of fixture.cases.entries()) {
    const rows = candidates[index];
    if (!Array.isArray(rows) || rows.length !== allowed.size
        || rows.some(x => !allowed.has(x.id) || x.case_id !== item.id)
        || new Set(rows.map(x => x.id)).size !== rows.length) {
      throw new Error('Unsafe or incomplete database candidates');
    }
    if (rows.some(x => x.keyword_rank !== null
        && (!Number.isFinite(x.keyword_relevance) || x.keyword_relevance <= 0))) {
      throw new Error('Lexical relevance unavailable: indexed scoring not proven');
    }
    const ranked = await inference(rerankerModel, {
      query: item.query, contexts: rows.map(x => ({ text: x.body })), top_k: rows.length,
    });
    if (!Array.isArray(ranked.response) || ranked.response.some(x => !Number.isFinite(x.score))) {
      throw new Error('Invalid reranker scores');
    }
    const indices = ranked.response.sort((a,b) => b.score-a.score || a.id-b.id).map(x => x.id);
    if (!Array.isArray(indices) || indices.length !== rows.length || new Set(indices).size !== rows.length
        || indices.some(x => !Number.isInteger(x) || x < 0 || x >= rows.length)) {
      throw new Error('Invalid reranker identifiers');
    }
    reports.push({ id: item.id, fused_rank: rows.findIndex(x => x.id === item.id) + 1,
      lexical_hits: rows.filter(x => x.keyword_rank !== null).length,
      reranked_rank: indices.findIndex(x => rows[x].id === item.id) + 1,
      top_5: indices.slice(0, 5).map(x => rows[x].id) });
  }
  const top1 = reports.filter(x => x.reranked_rank === 1).length;
  const top5 = reports.filter(x => x.reranked_rank >= 1 && x.reranked_rank <= 5).length;
  const report = { embedding_model: embeddingModel, reranker_model: rerankerModel,
    cases: reports.length, top1, top5, passes_top5_gate: top5 >= 16,
    fused_top1: reports.filter(x => x.fused_rank === 1).length,
    rerank_top1_delta: top1 - reports.filter(x => x.fused_rank === 1).length,
    fused_top5: reports.filter(x => x.fused_rank >= 1 && x.fused_rank <= 5).length,
    mrr: reports.reduce((sum,x) => sum + 1/x.reranked_rank,0)/reports.length,
    lexical_queries_with_hits: reports.filter(x => x.lexical_hits > 0).length,
    excluded_data_leaks: 0, duplicate_or_invented_ids: 0, cases_detail: reports };
  writeFileSync(join(directory, 'report.json'), JSON.stringify(report, null, 2), 'utf8');
  console.log(JSON.stringify(report));
}
try {
  const [command, output] = process.argv.slice(2);
  if (!output) throw new Error('Explicit output directory required');
  if (command === 'prepare') await prepare(resolve(output));
  else if (command === 'evaluate') await evaluate(resolve(output));
  else throw new Error('Expected prepare or evaluate');
} catch (error) {
  // Deliberately omit response bodies, request headers, and credential values.
  console.error(error instanceof Error ? error.message : 'Synthetic evaluation failed');
  process.exitCode = 1;
}
