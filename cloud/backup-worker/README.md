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

After downloading a selected generation's pointer, manifest and chunks through
the authenticated Cloudflare CLI, verify/decrypt offline:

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

For a database recovery check, provision the existing graph store/reader/runtime/
aggregate/integrity/backup-reader DDL in a fresh local PostgreSQL 17 container.
Label it `nebula.purpose=backup-restore` and publish its port on `127.0.0.1` only.
Then run `uv run --locked --with pg8000==1.31.8 python
scripts/cloud/restore-postgres-backup.py --container <name> --database <fresh-db>
--snapshot <verified-ndjson>` from the repository root. This refuses non-local
containers, an unlabeled target and nonempty tables; it never connects to the
cloud DB. Compare a new owner-reader export's counts and record hash with the
original backup before accepting recovery, then remove the temporary container.

Run synthetic checks with `node --test test/backup-worker.test.mjs`.
