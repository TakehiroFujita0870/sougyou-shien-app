-- After download/decryption/hash verification, replace the Edge handler with
-- an unconditional 410 and verify that response before withdrawing this role.
begin;
revoke nebula_migration_vault from postgres;
revoke all on all tables in schema nebula_migration from nebula_migration_vault;
revoke usage on schema nebula_migration from nebula_migration_vault;
commit;
-- Retain ciphertext and recovery keys. Platform administrators still own the
-- tables; withdrawing application grants does not revoke administrator access.
