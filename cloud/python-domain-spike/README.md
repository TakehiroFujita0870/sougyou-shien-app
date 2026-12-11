# Private Python domain spike

This Worker packages the repository's existing `backend/nebula` Python package
from a local path dependency and exercises the real MCP schemas, `Asset`
validation, and a synthetic read port at `/spike`. The synthetic write port is
a no-op recorder. Private `/home` and `/graph` read the approved owner database
through Hyperdrive using the existing projections; `/health` runs `SELECT 1`.
These routes never mutate records and have no public deployment route.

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
