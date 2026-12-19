# Private Python domain spike

This Worker packages the repository's existing `backend/nebula` Python package
from a local path dependency and exercises the real MCP schemas, `Asset`
validation, and a synthetic read port at `/spike`. The synthetic write port is
a no-op recorder. Private `/home` and `/graph` read the approved owner database
through Hyperdrive using the existing projections; `/health` runs `SELECT 1`.
The read routes never mutate records. Owner-bound Asset editing and archive /
restore use the separate `HYPERDRIVE_WRITE` binding and existing domain command
engine in one READ COMMITTED transaction.
Idea title/description editing and archive/restore also use this transaction
boundary through `/ideas/{id}` and `/records/idea/{id}/{action}`. Initial Idea
revision zero is valid. These routes never change sharing policy or overwrite
Markdown Briefs, and the public gateway applies the same session/CSRF checks.
The private MCP catalog advertises
the implemented read, capture, citation, normal `save_idea_brief` and
`append_research_finding` tools. Brief saving commits the Markdown first, then
prepares quote-free candidates in a second transaction before the canonical
processor applies them in a third transaction. Graph failures cannot roll back
the saved report, and application rollback leaves prepared candidates available
for bounded retry. Replays return the durable job's actual state, including
when the optional manifest is omitted. Unknown processing outcomes are reported
as unavailable rather than guessed success or pending. Without a manifest, an
unprepared job stays pending without consuming an attempt.
Campaign/Run/admin tools and `save_researched_idea_brief` remain
unadvertised until their respective HTTP composition is implemented.
The `search` tool uses the asynchronous hybrid search runtime and renders its
result through the existing MCP projection in the final read-only snapshot.
General MCP input is bounded to
1 MiB; Asset UI input remains 32 KiB. No route has a public deployment URL.
The gateway must authenticate the owner and apply its browser CSRF check before
forwarding writes.

After an owner edits or restores an idea or asset, the Web route makes the
same single-record indexing attempt as an MCP capture, after commit. Only a
current shareable revision can reach inference. Archiving invalidates search
in the write transaction. A failed refresh leaves the save intact and the
cloud schedule processes one queued record every 15 minutes. Once daily at
01:00 UTC it also checks at most 20 due, pending graph jobs with already-stored
candidates. Missing candidates, terminal failures and expired leases are not
automatically resumed. Processing rechecks the job under the owner lock, and
does not infer new facts or report an empty queue as full graph coverage.
These tasks run in Cloudflare and do not start a process on the owner's PC.

Owner graph administration reuses the existing `audit_graph`,
`propose_graph_cleanup` and `apply_graph_cleanup` contracts. Audit reads one
consistent owner snapshot without the UI's display limit. Proposal/application
reuses the existing candidate processor, revision checks and cleanup journal.
Application defaults to dry-run; deletion additionally requires the independent
server-owned `NEBULA_MCP_ALLOW_CLEANUP_DELETE=1` flag, which is disabled by
default. Private graph content is never returned by the administrative surface.
The synthetic PostgreSQL harness covers inventory beyond the UI limit,
archive/restore and persistent replay without changing original records.

Each transaction selects its storage from the database marker
`nebula_graph.relational_live`. The marker and writer privileges move in one
transaction. Both roles take ACCESS SHARE on the stable runtime_receipts
table before their first SELECT. The switch takes ACCESS EXCLUSIVE there
before the owner write lock. Marker lookup failures abort that request.
In relational mode the private exporter reads the versioned tables, receipts,
migration map and recovery journal from the same snapshot. It retains the
original limits and includes a checksum per table, including empty tables.

The private `POST /backup/export` route is available only over a service binding
with the fixed owner header. It exports the owner's original records, runtime
changes, receipts, aggregate snapshots and import/schema metadata from a single
read-only PostgreSQL snapshot. Its NDJSON framing includes exact-byte hashes and
counts; a failed or oversized export returns no partial backup. Limits are
32 MiB total, 256 KiB per frame and 100,000 frames including header/trailer.
This route is never exposed by the browser gateway or the MCP catalog. The
separate backup Worker encrypts the bytes before independent storage; exporting
alone is not proof that a usable backup was stored or restored.

From this directory, use the pinned Cloudflare CLI:

```sh
/home/hp/.local/bin/uv run --locked pywrangler dev
```

The source package points outside this directory to `../../backend/nebula`.
Its uv cache keys include those Python files. Before packaging changed domain
code, refresh the bundle and verify the adapter copy against the source:

```sh
/home/hp/.local/bin/uv run --locked pywrangler sync --force
sha256sum ../../backend/nebula/founder_graph_postgres_read.py python_modules/nebula/founder_graph_postgres_read.py
/home/hp/.local/bin/uv run --locked pywrangler deploy --dry-run
```

The Wrangler config disables `workers.dev` and preview URLs and declares no
public route. The internal caller uses a service binding.

The Postgres search runtime injects
`lexical.japanese_lexical_query` to preserve the accepted Japanese word-union
query, rather than treating a Japanese sentence as one quoted phrase. `/spike`
reports `lexical_api_smoke` for a fixed synthetic query, without AI or DB access;
ICU dictionaries may place word boundaries differently from Node, so this smoke
checks useful words rather than exact segmentation. Verify it in the actual
Python Worker before activation. Internal owner-only `POST /search-index/backfill`
and `POST /search-index/run` take at most 20 records. They are not forwarded by
the public gateway or published as MCP tools. Index population and
real Cloudflare inference require the explicit `shareable-only-v1` setting,
implementing the owner's approved scope of queries and current shareable search
text only. Private bodies are never indexed or sent. The derived search index
and pending index keys can be rebuilt after restoring the graph backup: apply
`graph-search.sql`, `graph-search-index-queue.sql`, then
`graph-search-source-generation.sql` before starting the index worker. This last
migration also works with the previous worker during rollout or rollback. A source
write changes the generation in the same transaction, so the worker can discard
stale inference results without traversing the graph under the write lock.
For owner graph auditing, apply `scripts/cloud/graph-audit-cache.sql` after
the generation migration. A cached page contains the authorized audit metadata.
Any graph write or scheduled change to relation validity forces a fresh projection.
Change the projection version when changing its disclosure or ordering rules.
To roll back the optimization, unset `AUDIT_PROJECTION` on the private Worker.
The free Worker expands the top eight fused lexical and vector candidates by up
to two graph hops. This limits CPU per request. Shareability and currentness
are rechecked after reranking, before returning results.
After a restore, run bounded keyset backfill and index batches. They are not additional knowledge records in the
backup format. The isolated SQL harness uses synthetic data only:
`node scripts/cloud/test-postgres-search.mjs` from the repository root.
