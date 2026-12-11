from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import json

import pytest

from nebula.founder_graph import (
    Claim,
    ClaimType,
    ContentChunk,
    EgressPolicy,
    Evidence,
    EvidencePolarity,
    Idea,
    MaterialKind,
    Source,
    SourceRevision,
    Status,
)
from nebula.founder_graph_job_store import FounderGraphJobStore
from nebula.founder_graph_mcp_research import McpResearchCampaignSurface, ResearchCampaignUnavailableError
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_neo4j_idea_brief import _decode_persisted_idea_brief
from nebula.founder_graph_postgres_brief_write import (
    PostgresIdeaBriefStore,
    PostgresIdeaBriefWriteService,
)
from nebula.founder_graph_postgres_idea_workspace import _NODE_BY_ID
from nebula.founder_graph_postgres_mcp_read import _FETCH_FAMILY
from nebula.founder_graph_postgres_read import _CITATIONS
from nebula.founder_graph_postgres_asset_write import (
    _SELECT_AUDIT,
    _SELECT_ID_COLLISIONS,
    _SELECT_NODE_ELEMENT_COLLISIONS,
    _SELECT_RECEIPT,
    _SELECT_RELATIONSHIP_COLLISIONS,
    _INSERT_NODE,
    _INSERT_RECEIPT,
)
from nebula.founder_graph_write import (
    GraphWriteError,
    IdempotencyConflictError,
    RevisionConflictError,
)
from nebula.idea_brief import IdeaBriefSection, IdeaBriefVersion


OWNER = "brief-owner-fixture"
NOW = datetime(2026, 12, 11, 8, 30, tzinfo=timezone.utc)


def _record(value, label: str, *, element_id: str | None = None):
    identity = element_id or f"archive:{value.id}"
    labels = [label]
    if label != "IdeaBriefVersion":
        labels.append("FounderGraphSearchable")
    return {
        "element_id": identity,
        "record_type": "node",
        "labels": labels,
        "properties": node_properties(value),
    }


def _idea_row(idea: Idea, *, depth: int = 0):
    props = node_properties(idea)
    return {
        "element_id": f"archive:{idea.id}",
        "labels": ["Idea", "FounderGraphSearchable"],
        "id": idea.id,
        "owner_id": OWNER,
        "node_type": props["node_type"],
        "status": props["status"],
        "revision": props["revision"],
        "supersedes_id": props.get("supersedes_id"),
        "egress_policy": props["egress_policy"],
        "payload_json": props["payload_json"],
        "depth": depth,
    }


class FakeCursor:
    """Synthetic DB-API cursor for owner-scoped atomic write behavior."""

    def __init__(self, idea: Idea, *, citations=(), isolation="read committed"):
        self.family = [_idea_row(idea)]
        self.records = [_record(idea, "Idea")]
        self.relationships = []
        self.citations = list(citations)
        self.runtime_nodes = []
        self.runtime_relationships = []
        self.runtime_receipts = []
        self.snapshots = []
        self.isolation = isolation
        self.calls = []
        self.rows = []
        self.savepoints = {}
        self.commits = 0
        self.fail_receipt_insert = False
        self.fail_job_snapshot = False

    def _visible_nodes(self):
        by_element = {row["element_id"]: deepcopy(row) for row in self.records}
        for row in self.runtime_nodes:
            by_element[row["element_id"]] = deepcopy(row["record"])
        latest = {}
        for snapshot in self.snapshots:
            previous = latest.get(snapshot["element_id"])
            if previous is None or previous["snapshot_sequence"] < snapshot["snapshot_sequence"]:
                latest[snapshot["element_id"]] = snapshot
        for element_id, snapshot in latest.items():
            by_element[element_id] = deepcopy(snapshot["record"])
        return list(by_element.values())

    def execute(self, sql, params=()):
        normalized = " ".join(sql.lower().split())
        values = params
        self.calls.append((sql, deepcopy(params)))
        self.rows = []
        if "pg_advisory_xact_lock" in normalized:
            return self
        if normalized == "select current_setting('transaction_isolation')":
            self.rows = [(self.isolation,)]
        elif normalized.startswith("savepoint "):
            name = normalized.split()[-1]
            self.savepoints[name] = deepcopy((self.runtime_nodes, self.runtime_relationships, self.runtime_receipts, self.snapshots))
        elif normalized.startswith("rollback to savepoint "):
            name = normalized.split()[-1]
            self.runtime_nodes, self.runtime_relationships, self.runtime_receipts, self.snapshots = deepcopy(self.savepoints[name])
        elif normalized.startswith("release savepoint "):
            self.savepoints.pop(normalized.split()[-1], None)
        elif "from nebula_graph.runtime_receipts" in normalized:
            owner_id, key = values
            self.rows = [deepcopy(row) for row in self.runtime_receipts
                         if row["owner_id"] == owner_id and row["idempotency_key"] == key]
        elif normalized == "select element_id,record::text from nebula_graph.read_nodes where record->'properties'->>'owner_id'=%s and (record->'labels') ? 'foundergraphaudit' and record->'properties'->>'idempotency_key'=%s order by element_id":
            owner_id, key = values
            self.rows = [
                {"element_id": row["element_id"], "record": json.dumps(row)}
                for row in self._visible_nodes()
                if row["properties"].get("owner_id") == owner_id
                and "FounderGraphAudit" in row["labels"]
                and row["properties"].get("idempotency_key") == key
            ]
        elif "with recursive target as" in normalized:
            owner_id, target_id = params["owner_id"], params["node_id"]
            self.rows = [deepcopy(row) for row in self.family
                         if row["owner_id"] == owner_id and row["id"] == target_id]
        elif normalized == "select element_id,record::text from nebula_graph.read_nodes where record->'properties'->>'owner_id'=%s and record->'properties'->>'id'=%s order by element_id limit 2":
            owner_id, identity = values
            self.rows = [
                {"element_id": row["element_id"], "record": json.dumps(row)}
                for row in self._visible_nodes()
                if row["properties"].get("owner_id") == owner_id and row["properties"].get("id") == identity
            ][:2]
        elif "from nebula_graph.read_nodes n" in normalized and "ideabriefversion" in normalized and "limit %(row_limit)s" not in normalized:
            owner_id, identity = values
            self.rows = [self._brief_projection(row) for row in self._visible_nodes()
                         if row["properties"].get("owner_id") == owner_id
                         and row["properties"].get("id") == identity
                         and "IdeaBriefVersion" in row["labels"]][:2]
        elif "limit %(row_limit)s" in normalized and "ideabriefversion" in normalized:
            owner_id, root_id = params["owner_id"], params["root_id"]
            limit = params["row_limit"]
            self.rows = [self._brief_projection(row) for row in self._visible_nodes()
                         if row["properties"].get("owner_id") == owner_id
                         and row["properties"].get("idea_lineage_root_id") == root_id
                         and "IdeaBriefVersion" in row["labels"]]
            self.rows.sort(key=lambda row: (row["revision"] or -1, row["id"]))
            self.rows = self.rows[:limit]
        elif "with e as" in normalized:
            self.rows = deepcopy(self.citations)
        elif normalized == "select operation,fingerprint,receipt::text from nebula_graph.runtime_receipts where owner_id=%s and idempotency_key=%s":
            owner_id, key = values
            self.rows = [
                {**row, "receipt": json.dumps(row["receipt"])} for row in self.runtime_receipts
                if row["owner_id"] == owner_id and row["idempotency_key"] == key
            ]
        elif normalized.startswith("select record->'properties'->>'id' from nebula_graph.read_nodes"):
            owner_id, wanted = values
            self.rows = [{"id": row["properties"]["id"]} for row in self._visible_nodes()
                         if row["properties"].get("owner_id") == owner_id and row["properties"].get("id") in wanted]
        elif normalized.startswith("select element_id from nebula_graph.read_nodes where element_id=any"):
            wanted = set(values[0])
            self.rows = [{"element_id": row["element_id"]} for row in self._visible_nodes()
                         if row["element_id"] in wanted]
        elif normalized.startswith("select element_id from nebula_graph.read_relationships"):
            wanted, owner_id, logical_ids = set(values[0]), values[1], set(values[2])
            self.rows = [{"element_id": row["element_id"]} for row in self.relationships
                         if row["element_id"] in wanted or row.get("record", {}).get("properties", {}).get("owner_id") == owner_id
                         and row.get("record", {}).get("properties", {}).get("id") in logical_ids]
        elif normalized.startswith("insert into nebula_graph.runtime_nodes"):
            element_id, raw = values
            self.runtime_nodes.append({"element_id": element_id, "record": json.loads(raw)})
        elif normalized.startswith("insert into nebula_graph.runtime_receipts"):
            if self.fail_receipt_insert:
                raise RuntimeError("synthetic receipt insert failure")
            owner_id, key, operation, fingerprint, raw = values
            self.runtime_receipts.append({
                "owner_id": owner_id, "idempotency_key": key, "operation": operation,
                "fingerprint": fingerprint, "receipt": json.loads(raw),
            })
        elif normalized.startswith("insert into nebula_graph.aggregate_snapshots"):
            if self.fail_job_snapshot:
                raise RuntimeError("synthetic aggregate insert failure")
            updated_at, owner_id, root_id, current_brief_id = values
            for row in self._visible_nodes():
                props = row["properties"]
                if (
                    props.get("owner_id") == owner_id
                    and "FounderGraphJob" in row["labels"]
                    and props.get("idea_lineage_root_id") == root_id
                    and props.get("brief_id") != current_brief_id
                    and props.get("state") in {"pending", "leased"}
                ):
                    sequence = max((item["snapshot_sequence"] for item in self.snapshots
                                    if item["element_id"] == row["element_id"]), default=0) + 1
                    changed = deepcopy(row)
                    changed["properties"].update({
                        "state": "superseded", "lease_owner": None,
                        "lease_token": None, "lease_expires_at": None,
                        "updated_at": updated_at,
                    })
                    self.snapshots.append({
                        "element_id": row["element_id"], "snapshot_sequence": sequence,
                        "record": changed,
                    })
        else:
            raise AssertionError(f"unexpected SQL: {sql}")
        return self

    @staticmethod
    def _brief_projection(record):
        props = record["properties"]
        raw_revision = props.get("revision")
        revision = raw_revision if type(raw_revision) is int else None
        return {
            "id": props.get("id"), "owner_id": props.get("owner_id"),
            "node_type": props.get("node_type"), "revision": revision,
            "idea_lineage_root_id": props.get("idea_lineage_root_id"),
            "supersedes_id": props.get("supersedes_id"),
            "payload_json": props.get("payload_json"),
        }

    def fetchall(self):
        return deepcopy(self.rows)

    def commit(self):
        self.commits += 1


def _idea():
    return Idea(
        id="idea-current", owner_id=OWNER, title="Synthetic idea",
        status=Status.ACTIVE, egress_policy=EgressPolicy.SHAREABLE,
    )


def _args(key: str, expected: int, *, section_prefix: str = "section", markdown: str = "# saved Markdown",
          evidence_id: str | None = None, prior_research: bool = False):
    sections = []
    for index in range(8):
        section = {"index": index, "content": f"{section_prefix} {index}"}
        if evidence_id and index == 0:
            section["evidence_ids"] = [evidence_id]
        sections.append(section)
    result = {
        "idea_id": "idea-current",
        "expected_revision": expected,
        "sections": sections,
        "report_markdown": markdown,
        "change_reason": "synthetic save",
        "egress_policy": "shareable" if prior_research else "local_only",
        "idempotency_key": key,
    }
    if prior_research:
        result["origin"] = "prior_research_import"
    return result


def _surface(cursor):
    writes = PostgresIdeaBriefWriteService(cursor, OWNER)
    return writes, McpResearchCampaignSurface(writes, PostgresIdeaBriefStore(writes))


def _by_label(cursor, label):
    return [row for row in cursor._visible_nodes() if label in row["labels"]]


def test_save_idea_brief_appends_markdown_audit_job_and_receipt_atomically():
    cursor = FakeCursor(_idea())
    writes, surface = _surface(cursor)

    receipt = surface.call("save_idea_brief", _args("brief-first", 0), owner_id=OWNER)

    assert receipt.operation == "save_idea_brief"
    assert receipt.target_type == "idea_brief_version" and receipt.revision == 1
    assert receipt.candidate_processing["state"] == "pending"
    brief_record = _by_label(cursor, "IdeaBriefVersion")[0]
    decoded = _decode_persisted_idea_brief({
        key: brief_record["properties"].get(key)
        for key in ("id", "owner_id", "node_type", "revision", "idea_lineage_root_id", "supersedes_id", "payload_json")
    }, owner_id=OWNER, legacy_label_checked=True)
    assert decoded.report_markdown == "# saved Markdown"
    assert len(_by_label(cursor, "FounderGraphAudit")) == 1
    jobs = _by_label(cursor, "FounderGraphJob")
    assert len(jobs) == 1
    job = jobs[0]["properties"]
    assert job["id"] == FounderGraphJobStore.job_id_for(OWNER, decoded.id)
    assert job["state"] == "pending" and job["attempt_count"] == 0 and job["max_attempts"] == 5
    assert job["candidate_manifest_json"] is None and job["candidate_payloads_json"] is None
    assert len(cursor.runtime_receipts) == 1
    assert cursor.commits == 0
    assert "pg_advisory_xact_lock" in cursor.calls[0][0]
    assert cursor.calls[0][1] == ("nebula-write:" + OWNER,)
    assert cursor.calls[1][0] == "SELECT current_setting('transaction_isolation')"
    assert not any("update " in sql.lower() or "delete " in sql.lower() for sql, _ in cursor.calls)
    assert writes.get(decoded.id) == decoded


def test_replay_and_changed_payload_preserve_receipt_without_second_job():
    cursor = FakeCursor(_idea())
    _writes, surface = _surface(cursor)
    arguments = _args("brief-replay", 0)
    first = surface.call("save_idea_brief", arguments, owner_id=OWNER)
    before = (len(cursor.runtime_nodes), len(cursor.runtime_receipts), len(cursor.snapshots))

    replay = surface.call("save_idea_brief", arguments, owner_id=OWNER)

    assert replay.replayed is True
    assert replay.target_id == first.target_id
    assert (len(cursor.runtime_nodes), len(cursor.runtime_receipts), len(cursor.snapshots)) == before
    with pytest.raises(IdempotencyConflictError):
        surface.call("save_idea_brief", {**arguments, "report_markdown": "different"}, owner_id=OWNER)


def test_imported_audit_without_runtime_receipt_replays_the_saved_brief():
    original = FakeCursor(_idea())
    _writes, surface = _surface(original)
    arguments = _args("brief-imported-audit", 0)
    first = surface.call("save_idea_brief", arguments, owner_id=OWNER)

    imported = FakeCursor(_idea())
    imported.records = deepcopy(original._visible_nodes())
    _writes_after_import, imported_surface = _surface(imported)
    replay = imported_surface.call("save_idea_brief", arguments, owner_id=OWNER)

    assert replay.replayed is True and replay.target_id == first.target_id
    assert not imported.runtime_nodes and not imported.runtime_receipts


def test_failure_after_appends_rolls_back_brief_job_audit_and_receipt_together():
    cursor = FakeCursor(_idea())
    cursor.fail_job_snapshot = True
    _writes, surface = _surface(cursor)

    with pytest.raises(ResearchCampaignUnavailableError):
        surface.call("save_idea_brief", _args("brief-rollback", 0), owner_id=OWNER)

    assert not cursor.runtime_nodes
    assert not cursor.runtime_receipts
    assert not cursor.snapshots
    assert cursor.commits == 0


def test_new_brief_supersedes_old_pending_job_with_append_only_snapshot():
    cursor = FakeCursor(_idea())
    _writes, surface = _surface(cursor)
    first = surface.call("save_idea_brief", _args("brief-v1", 0), owner_id=OWNER)
    second = surface.call(
        "save_idea_brief",
        _args("brief-v2", 1, section_prefix="revised", markdown="# next Markdown"),
        owner_id=OWNER,
    )

    assert first.revision == 1 and second.revision == 2
    assert len(cursor.snapshots) == 1
    old_job = next(row for row in _by_label(cursor, "FounderGraphJob") if row["properties"]["brief_id"] == first.target_id)
    assert old_job["properties"]["state"] == "superseded"
    assert old_job["properties"]["lease_owner"] is None
    assert old_job["properties"]["lease_token"] is None
    assert old_job["properties"]["lease_expires_at"] is None
    assert old_job["properties"]["updated_at"].endswith("Z")
    new_job = next(row for row in _by_label(cursor, "FounderGraphJob") if row["properties"]["brief_id"] == second.target_id)
    assert new_job["properties"]["state"] == "pending"


def test_stale_brief_revision_and_repeatable_read_fail_before_appending():
    cursor = FakeCursor(_idea())
    _writes, surface = _surface(cursor)
    surface.call("save_idea_brief", _args("brief-one", 0), owner_id=OWNER)
    before = (len(cursor.runtime_nodes), len(cursor.runtime_receipts))
    with pytest.raises(RevisionConflictError):
        surface.call("save_idea_brief", _args("brief-stale", 0), owner_id=OWNER)
    assert (len(cursor.runtime_nodes), len(cursor.runtime_receipts)) == before

    other = FakeCursor(_idea(), isolation="repeatable read")
    writes = PostgresIdeaBriefWriteService(other, OWNER)
    with pytest.raises(GraphWriteError):
        writes.latest("idea-current")
    assert len(other.calls) == 2
    assert "pg_advisory_xact_lock" in other.calls[0][0]
    assert other.calls[1][0] == "SELECT current_setting('transaction_isolation')"
    assert not other.runtime_nodes


def _shareable_evidence_records():
    source_text = "Synthetic citation source text."
    source = Source(
        id="source-cite", owner_id=OWNER, title="Synthetic source", kind=MaterialKind.WEB,
        locator="https://example.test/source", current_revision_id="revision-cite", revision=1,
        egress_policy=EgressPolicy.SHAREABLE,
    )
    revision = SourceRevision(
        id="revision-cite", owner_id=OWNER, source_id=source.id, content=source_text,
        locator=source.locator, revision=1, egress_policy=EgressPolicy.SHAREABLE,
    )
    chunk = ContentChunk(
        id="chunk-cite", owner_id=OWNER, source_revision_id=revision.id, ordinal=0,
        char_start=0, char_end=len(source_text), text=source_text, egress_policy=EgressPolicy.SHAREABLE,
    )
    claim = Claim(
        id="claim-cite", owner_id=OWNER, text="Synthetic claim", claim_type=ClaimType.FACT,
        egress_policy=EgressPolicy.SHAREABLE,
    )
    evidence = Evidence(
        id="evidence-cite", owner_id=OWNER, claim_id=claim.id, source_revision_id=revision.id,
        content_chunk_id=chunk.id, char_start=0, char_end=len(source_text), locator=f"chars:0-{len(source_text)}",
        content_hash=chunk.text_hash, polarity=EvidencePolarity.SUPPORTS, egress_policy=EgressPolicy.SHAREABLE,
    )
    values = {
        value.id: value for value, _label in (
            (source, "Source"), (revision, "SourceRevision"), (chunk, "ContentChunk"),
            (claim, "Claim"), (evidence, "Evidence"),
        )
    }
    return tuple(_record(value, label) for value, label in (
        (source, "Source"), (revision, "SourceRevision"), (chunk, "ContentChunk"),
        (claim, "Claim"), (evidence, "Evidence"),
    )), evidence, values


def _valid_citation_row(evidence, values):
    payload = lambda node_id: node_properties(values[node_id])["payload_json"]
    chunk = values[evidence.content_chunk_id]
    revision = values[evidence.source_revision_id]
    source = values[revision.source_id]
    return {
        "evidence_id": evidence.id,
        "evidence_owner_id": OWNER,
        "evidence_status": "active",
        "evidence_egress_policy": "shareable",
        "evidence_payload_json": payload(evidence.id),
        "evidence_edge_count": 1,
        "revision_edge_count": 1,
        "source_history_edge_count": 1,
        "source_current_edge_count": 1,
        "source_current_edge_total": 1,
        "claim_id": evidence.claim_id,
        "claim_owner_id": OWNER,
        "claim_status": "active",
        "claim_payload_json": payload(evidence.claim_id),
        "lineages": [{
            "chunk_id": evidence.content_chunk_id,
            "chunk_labels": ["ContentChunk"],
            "chunk_owner_id": OWNER,
            "chunk_status": "active",
            "chunk_source_revision_id": evidence.source_revision_id,
            "chunk_payload_json": payload(chunk.id),
            "revision_id": evidence.source_revision_id,
            "revision_owner_id": OWNER,
            "revision_status": "active",
            "revision_payload_json": payload(revision.id),
            "source_id": source.id,
            "source_owner_id": OWNER,
            "source_status": "active",
            "source_payload_json": payload(source.id),
        }],
    }


def test_prior_research_save_requires_existing_valid_postgres_citation_lineage():
    records, evidence, values = _shareable_evidence_records()
    cursor = FakeCursor(_idea(), citations=[_valid_citation_row(evidence, values)])
    cursor.records.extend(records)
    # The source, chunk and Evidence structural relationships are part of the
    # query's proof; this synthetic row stands for the existing Postgres citation
    # projection and is deliberately checked by its shared validator.
    writes, surface = _surface(cursor)
    initial = surface.call("save_idea_brief", _args("brief-initial", 0), owner_id=OWNER)
    imported = surface.call(
        "save_idea_brief",
        _args("brief-import", 1, evidence_id=evidence.id, prior_research=True),
        owner_id=OWNER,
    )
    assert imported.revision == 2 and imported.target_id != initial.target_id
    assert any("WITH e AS" in sql for sql, _ in cursor.calls)

    bad_cursor = FakeCursor(_idea(), citations=[{**_valid_citation_row(evidence, values), "source_current_edge_total": 0}])
    bad_cursor.records.extend(records)
    bad_writes, bad_surface = _surface(bad_cursor)
    bad_surface.call("save_idea_brief", _args("brief-initial-bad", 0), owner_id=OWNER)
    before = len(bad_cursor.runtime_nodes)
    with pytest.raises(ResearchCampaignUnavailableError):
        bad_surface.call(
            "save_idea_brief",
            _args("brief-import-bad", 1, evidence_id=evidence.id, prior_research=True),
            owner_id=OWNER,
        )
    assert len(bad_cursor.runtime_nodes) == before
