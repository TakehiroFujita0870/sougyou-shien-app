# Private encrypted backups

This route-less Worker runs the same backup function from its daily scheduled
event and private owner-only `POST /backup/run`. It fetches a single consistent
NDJSON snapshot from `DOMAIN_API /backup/export`; it is not an MCP tool.
Do not forward this route through the public gateway.

Only ciphertext is written to the dedicated `BACKUP_KV` namespace. Each
generation uses a fresh AES-256-GCM key and unique chunk IVs with generation /
object-specific authenticated data. RSA-OAEP-SHA256 wraps the key for
`BACKUP_RECIPIENT_PUBLIC_JWK`. The private recipient key stays offline and must
be retained separately from this PC to survive loss of the PC.

The encrypted manifest records chunk hashes, sizes, table counts and the exact
NDJSON record hash. The final pointer is published after all encrypted objects;
seven daily generations are retained. A visible successful run on the same UTC
day is refused. KV is eventually consistent and has no compare-and-swap: do not
run manual and scheduled backups concurrently, and do not claim distributed
exactly-once execution or immediate visibility. Ambiguous pointer-write failures
retain the staged generation rather than deleting a possibly published copy.

Bounds: 32 MiB total cleartext, 256 KiB per line, 100,000 frames and 1 MiB chunks.
No record bodies, keys or backend diagnostics are logged. Failure is generic and
does not replace the prior pointer before the new encrypted generation is ready.

Use a private temporary directory for the selected generation. Download the
pointer, manifest and chunks with the authenticated Cloudflare CLI. From
`cloud/backup-worker`, verify and decrypt offline.

```sh
node scripts/verify-backup.mjs --directory /private/download \
  --private-key /private/backup-key/private.jwk --output /private/new-snapshot.ndjson
```

The destination must not exist. It is published atomically only after integrity
checks, with private file permissions. The verifier proves encrypted byte/frame
integrity; the separate isolated database restore check proves row constraints,
ownership and relationship consistency. Neither a successful export nor an
encrypted object upload alone proves recoverability. Credentials and application
deployment configuration require separate owner-controlled recovery copies.

Choose the restore command from the verified snapshot header's `format`.
The encrypted storage prefix and pointer stay at v1 for both formats. Keep
plaintext and key material out of logs and delete the temporary plaintext
when verification finishes.

**Relational snapshots (`nebula-backup-v2`).** Run the following command at
the repository root in Linux or WSL. If Docker Desktop is the available
engine, set `NEBULA_DOCKER_CLI` to its executable path.

```sh
uv run --locked --with pg8000==1.31.8 python scripts/cloud/restore-relational.py --stdin < /private/new-snapshot.ndjson
```

The check creates a temporary local PostgreSQL 17 database in memory, restores
the owner tables, compares a fresh export with the original records and table
hashes, and removes the container. It leaves production untouched. Search
indexes are derived. Rebuild them from current shareable records and check
search separately before switching traffic. The [cutover and reversal
procedure](../../docs/plans/nebula-implementation-master-plan.md#本番切替復帰の手順)
covers switching an existing installation.

**Legacy snapshots (`nebula-backup-v1`).** Provision the existing graph
store/reader/runtime/aggregate/integrity/backup-reader DDL in a fresh local
PostgreSQL 17 container.
Label it `nebula.purpose=backup-restore` and publish its port on `127.0.0.1` only.
Then run `uv run --locked --with pg8000==1.31.8 python
scripts/cloud/restore-postgres-backup.py --container <name> --database <fresh-db>
--snapshot <verified-ndjson>` from the repository root. This refuses non-local
containers, an unlabeled target and nonempty tables; it never connects to the
cloud DB. Compare a new owner-reader export's counts and record hash with the
original backup before accepting recovery, then remove the temporary container.

Run synthetic checks with `node --test test/backup-worker.test.mjs`.
