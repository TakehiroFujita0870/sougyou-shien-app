import { createHash } from "node:crypto";

export const V2_FORMAT = "nebula-backup-v2";
export const V2_TABLES = Object.freeze([
  "record_versions", "ideas", "assets", "reports", "report_sections", "sources", "source_versions",
  "passages", "claims", "evidence", "facets", "section_claims", "section_evidence", "relations",
  "relation_evidence", "campaigns", "campaign_states", "research_runs", "run_evidence", "decisions",
  "decision_refs", "graph_jobs", "events", "record_shapes", "core_section_shapes", "core_body_nulls",
  "source_load_shapes", "operation_property_keys", "link_witnesses", "operation_shapes", "cleanup_receipts",
  "migration_map", "runtime_receipts", "write_journal",
]);

// Hash the original UTF-8 record lines, including their LF, in each table's order.
export class TableProof {
  constructor() {
    this.counts = Object.fromEntries(V2_TABLES.map((table) => [table, 0]));
    this.hashes = new Map();
  }

  add(table, line) {
    if (typeof table !== "string" || !Object.hasOwn(this.counts, table)) return false;
    if (!this.hashes.has(table)) this.hashes.set(table, createHash("sha256"));
    this.hashes.get(table).update(line).update("\n");
    this.counts[table] += 1;
    return true;
  }

  matches(counts, hashes) {
    if (!counts || !hashes || typeof counts !== "object" || typeof hashes !== "object"
      || Array.isArray(counts) || Array.isArray(hashes)
      || Object.keys(counts).length !== V2_TABLES.length || Object.keys(hashes).length !== V2_TABLES.length) return false;
    return V2_TABLES.every((table) => counts[table] === this.counts[table]
      && hashes[table] === (this.hashes.get(table) ?? createHash("sha256")).digest("hex"));
  }
}
