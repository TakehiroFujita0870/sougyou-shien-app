-- Run only after whole-file hash/count/endpoint/privilege verification.
begin;
revoke nebula_graph_importer from postgres;
revoke all on all tables in schema nebula_graph from nebula_graph_importer;
revoke all on all functions in schema nebula_graph from nebula_graph_importer;
revoke usage on schema nebula_graph from nebula_graph_importer;
commit;
-- Replace the import Edge handler with unconditional 410 and remove its
-- temporary local bearer token. Retain original snapshots and recovery keys.
