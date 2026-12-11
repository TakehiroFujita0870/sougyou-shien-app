-- Private encrypted migration artifacts; never a product API or a raw-data export.
begin;
create role nebula_migration_vault nologin noinherit nobypassrls;
grant nebula_migration_vault to postgres with inherit false, set true;
create schema nebula_migration;
revoke all on schema nebula_migration from public, anon, authenticated;
grant usage on schema nebula_migration to nebula_migration_vault;
create table nebula_migration.expected_artifacts (
  id text primary key check (id ~ '^artifact-[0-9](-part-[0-9])?$'),
  content_hash text not null check (content_hash ~ '^[a-f0-9]{64}$'),
  bytes integer not null check (bytes between 37 and 20000000),
  unique (id, content_hash, bytes)
);
create table nebula_migration.artifacts (
  id text primary key,
  content_hash text not null,
  bytes integer not null,
  ciphertext bytea not null,
  created_at timestamptz not null default now(),
  foreign key (id, content_hash, bytes)
    references nebula_migration.expected_artifacts (id, content_hash, bytes),
  check (octet_length(ciphertext) = bytes),
  check (encode(sha256(ciphertext), 'hex') = content_hash)
);
alter table nebula_migration.expected_artifacts enable row level security;
alter table nebula_migration.artifacts enable row level security;
revoke all on all tables in schema nebula_migration from public, anon, authenticated;
grant select on nebula_migration.expected_artifacts to nebula_migration_vault;
grant select, insert on nebula_migration.artifacts to nebula_migration_vault;
create policy vault_expected_read on nebula_migration.expected_artifacts
  for select to nebula_migration_vault using (true);
create policy vault_read on nebula_migration.artifacts
  for select to nebula_migration_vault using (true);
create policy vault_insert on nebula_migration.artifacts
  for insert to nebula_migration_vault with check (true);
commit;
