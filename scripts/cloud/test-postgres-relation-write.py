"""Synthetic PostgreSQL 17 integration check for relation candidate writes.

Run with: uv run --locked --with pg8000==1.31.8 python scripts/cloud/test-postgres-relation-write.py
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Barrier
from time import sleep
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

import pg8000.dbapi
from nebula.founder_graph import (
    Asset,
    Claim,
    ContentChunk,
    EgressPolicy,
    Evidence,
    EvidencePolarity,
    Idea,
    MaterialKind,
    NodeType,
    RelationAssertion,
    RelationType,
    RelationshipStatus,
    Source,
    SourceRevision,
    Status,
)
from nebula.founder_graph_candidate_job_processor import RelationCandidateJobProcessor
from nebula.founder_graph_job_store import FounderGraphJobStore, JobState
from nebula.founder_graph_neo4j_codec import node_properties
from nebula.founder_graph_postgres_brief_write import (
    PostgresIdeaBriefStore,
    PostgresIdeaBriefWriteService,
)
from nebula.founder_graph_postgres_job_store import PostgresFounderGraphJobStore
from nebula.founder_graph_postgres_relation_write import PostgresRelationWriteService
from nebula.founder_graph_postgres_write_common import runtime_node_record
from nebula.founder_graph_write import GraphWriteError, RevisionConflictError
from nebula.idea_brief import IdeaBriefSection, IdeaBriefVersion, SECTION_TITLES


OWNER = "owner-mvp"
CONTAINER = f"nebula-relation-write-{os.getpid()}"
DOCKER = os.environ.get("NEBULA_DOCKER_CLI", "docker")
NOW = datetime.now(timezone.utc) - timedelta(minutes=10)
IDEA = "idea-relation-pg"
ASSET = "asset-relation-pg"
OLD_ASSET = "asset-relation-pg-old"
NEW_ASSET = "asset-relation-pg-current"
CLAIM = "claim-relation-pg"
EVIDENCE = "evidence-relation-pg"
SOURCE = "source-relation-pg"
SOURCE_REVISION = "source-revision-relation-pg"
CHUNK = "chunk-relation-pg"
PRIVATE_CLAIM = "claim-private-relation-pg"
PRIVATE_EVIDENCE = "evidence-private-relation-pg"
PRIVATE_SOURCE = "source-private-relation-pg"
PRIVATE_REVISION = "source-revision-private-relation-pg"
PRIVATE_CHUNK = "chunk-private-relation-pg"
EXTERNAL_QUOTE = "The synthetic source supports a small workshop pilot."
HYPOTHESIS_QUOTE = "The current idea can reuse the local workshop asset."
pg8000.dbapi.paramstyle = "pyformat"


def docker(*args, input_text=None, check=True):
    result = subprocess.run(
        [DOCKER, *args], input=input_text, text=True, capture_output=True, timeout=120,
    )
    if check and result.returncode:
        raise RuntimeError("isolated Docker operation failed")
    return result.stdout.strip()


def psql(sql):
    return docker(
        "exec", "-i", CONTAINER, "psql", "-X", "-U", "postgres",
        "-v", "ON_ERROR_STOP=1", "-qAt", input_text=sql,
    )


def literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def writer_connection(port: int):
    connection = pg8000.dbapi.connect(
        host="127.0.0.1", port=port, user="postgres", database="postgres", timeout=5,
    )
    cursor = connection.cursor()
    cursor.execute("SET ROLE nebula_graph_writer")
    connection.commit()
    return connection, cursor


def stored_time(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def runtime_relationship(
    edge_type: str,
    source_id: str,
    target_id: str,
    *,
    edge_owner: str = OWNER,
):
    from nebula.founder_graph_postgres_asset_write import _runtime_element_id

    identity = _runtime_element_id(
        "relationship", edge_owner, f"{edge_type}:{source_id}:{target_id}",
    )
    return {
        "element_id": identity,
        "record_type": "relationship",
        "type": edge_type,
        "start_node_element_id": _runtime_element_id("node", OWNER, source_id),
        "end_node_element_id": _runtime_element_id("node", OWNER, target_id),
        "properties": {"id": identity, "owner_id": edge_owner},
    }


def _record(node, labels):
    return runtime_node_record(OWNER, node.id, labels, node_properties(node))


def seed_graph(cursor):
    source_text = "Synthetic public evidence for a small workshop pilot."
    private_text = "Synthetic private source evidence."
    public_source = Source(
        id=SOURCE, owner_id=OWNER, title="Synthetic public source",
        kind=MaterialKind.WEB, locator="https://example.test/synthetic-public",
        current_revision_id=SOURCE_REVISION, revision=1,
        egress_policy=EgressPolicy.SHAREABLE,
    )
    public_revision = SourceRevision(
        id=SOURCE_REVISION, owner_id=OWNER, source_id=SOURCE,
        content=source_text, locator=public_source.locator,
        egress_policy=EgressPolicy.SHAREABLE,
    )
    public_chunk = ContentChunk(
        id=CHUNK, owner_id=OWNER, source_revision_id=SOURCE_REVISION,
        ordinal=0, char_start=0, char_end=len(source_text), text=source_text,
        egress_policy=EgressPolicy.SHAREABLE,
    )
    public_claim = Claim(
        id=CLAIM, owner_id=OWNER, text="The synthetic source supports a small workshop pilot.",
        confidence=0.9, evidence_ids=(EVIDENCE,), egress_policy=EgressPolicy.SHAREABLE,
    )
    public_evidence = Evidence(
        id=EVIDENCE, owner_id=OWNER, claim_id=CLAIM,
        source_revision_id=SOURCE_REVISION, content_chunk_id=CHUNK,
        locator=f"chars:0-{len(source_text)}", char_start=0, char_end=len(source_text),
        polarity=EvidencePolarity.SUPPORTS, content_hash=public_chunk.text_hash,
        egress_policy=EgressPolicy.SHAREABLE,
    )
    private_source = Source(
        id=PRIVATE_SOURCE, owner_id=OWNER, title="Synthetic private source",
        kind=MaterialKind.WEB, locator="https://example.test/synthetic-private",
        current_revision_id=PRIVATE_REVISION, revision=1,
    )
    private_revision = SourceRevision(
        id=PRIVATE_REVISION, owner_id=OWNER, source_id=PRIVATE_SOURCE,
        content=private_text, locator=private_source.locator,
    )
    private_chunk = ContentChunk(
        id=PRIVATE_CHUNK, owner_id=OWNER, source_revision_id=PRIVATE_REVISION,
        ordinal=0, char_start=0, char_end=len(private_text), text=private_text,
    )
    private_claim = Claim(
        id=PRIVATE_CLAIM, owner_id=OWNER, text="Synthetic private claim.", confidence=0.7,
        evidence_ids=(PRIVATE_EVIDENCE,),
    )
    private_evidence = Evidence(
        id=PRIVATE_EVIDENCE, owner_id=OWNER, claim_id=PRIVATE_CLAIM,
        source_revision_id=PRIVATE_REVISION, content_chunk_id=PRIVATE_CHUNK,
        locator=f"chars:0-{len(private_text)}", char_start=0, char_end=len(private_text),
        polarity=EvidencePolarity.SUPPORTS, content_hash=private_chunk.text_hash,
    )
    idea = Idea(
        id=IDEA, owner_id=OWNER, title="Synthetic relation writer Idea",
        egress_policy=EgressPolicy.SHAREABLE,
    )
    asset = Asset(
        id=ASSET, owner_id=OWNER, name="Synthetic workshop asset",
        description="Shareable synthetic fixture.", egress_policy=EgressPolicy.SHAREABLE,
    )
    old_asset = Asset(
        id=OLD_ASSET, owner_id=OWNER, name="Superseded synthetic asset",
        description="Old endpoint fixture.", status=Status.SUPERSEDED,
        egress_policy=EgressPolicy.SHAREABLE,
    )
    new_asset = Asset(
        id=NEW_ASSET, owner_id=OWNER, name="Current synthetic asset",
        description="Replacement endpoint fixture.", revision=2,
        supersedes_id=OLD_ASSET, egress_policy=EgressPolicy.SHAREABLE,
    )
    node_specs = (
        (idea, ("Idea", "FounderGraphSearchable")),
        (asset, ("Asset", "FounderGraphSearchable")),
        (old_asset, ("Asset", "FounderGraphSearchable")),
        (new_asset, ("Asset", "FounderGraphSearchable")),
        (public_source, ("Source",)),
        (public_revision, ("SourceRevision",)),
        (public_chunk, ("ContentChunk",)),
        (public_claim, ("Claim", "FounderGraphSearchable")),
        (public_evidence, ("Evidence", "FounderGraphSearchable")),
        (private_source, ("Source",)),
        (private_revision, ("SourceRevision",)),
        (private_chunk, ("ContentChunk",)),
        (private_claim, ("Claim", "FounderGraphSearchable")),
        (private_evidence, ("Evidence", "FounderGraphSearchable")),
    )
    for node, labels in node_specs:
        record = _record(node, labels)
        cursor.execute(
            "INSERT INTO nebula_graph.runtime_nodes(element_id,record) VALUES(%s,%s::jsonb)",
            (record["element_id"], json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
        )
    edge_specs = (
        ("HAS_CHUNK", SOURCE_REVISION, CHUNK),
        ("EVIDENCE_FROM", EVIDENCE, CHUNK),
        ("HAS_SOURCE_REVISION", SOURCE, SOURCE_REVISION),
        ("CURRENT_SOURCE_REVISION", SOURCE, SOURCE_REVISION),
        ("HAS_CHUNK", PRIVATE_REVISION, PRIVATE_CHUNK),
        ("EVIDENCE_FROM", PRIVATE_EVIDENCE, PRIVATE_CHUNK),
        ("HAS_SOURCE_REVISION", PRIVATE_SOURCE, PRIVATE_REVISION),
        ("CURRENT_SOURCE_REVISION", PRIVATE_SOURCE, PRIVATE_REVISION),
    )
    for edge_type, source_id, target_id in edge_specs:
        record = runtime_relationship(edge_type, source_id, target_id)
        cursor.execute(
            "INSERT INTO nebula_graph.runtime_relationships(element_id,record) VALUES(%s,%s::jsonb)",
            (record["element_id"], json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
        )


def verify_foreign_edge_exclusion(port: int):
    foreign_edge = runtime_relationship(
        "EVIDENCE_FROM", EVIDENCE, CHUNK, edge_owner="other-synthetic-owner",
    )
    encoded = json.dumps(foreign_edge, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    psql(
        "INSERT INTO nebula_graph.runtime_relationships(element_id,record) VALUES("
        f"{literal(foreign_edge['element_id'])},{literal(encoded)}::jsonb)"
    )

    # Read as the isolated database administrator so the test exercises the SQL
    # owner predicate itself, even though the production writer's RLS hides this row.
    connection = pg8000.dbapi.connect(
        host="127.0.0.1", port=port, user="postgres", database="postgres", timeout=5,
    )
    try:
        cursor = connection.cursor()
        graph = SimpleNamespace(
            _nodes={EVIDENCE: SimpleNamespace(content_chunk_id=CHUNK)},
            _structural_edges=[],
        )
        PostgresRelationWriteService(cursor, OWNER)._seed_evidence_edges(graph, (EVIDENCE,))
        evidence_edges = [edge for edge in graph._structural_edges if edge[1] == "EVIDENCE_FROM"]
        if len(evidence_edges) != 1 or evidence_edges[0] != (EVIDENCE, "EVIDENCE_FROM", CHUNK):
            raise AssertionError("foreign-owner Evidence edge entered canonical grounding")
        if len(graph._structural_edges) != 2:
            raise AssertionError("valid owner-scoped structural references changed unexpectedly")
    finally:
        connection.close()


def verify_legacy_ownerless_edge_inclusion(port: int):
    evidence_element = "legacy-ownerless-evidence-node"
    chunk_element = "legacy-ownerless-chunk-node"
    edge_element = "legacy-ownerless-evidence-from"
    evidence_record = {
        "element_id": evidence_element,
        "record_type": "node",
        "labels": ["Evidence"],
        "properties": {"id": EVIDENCE, "owner_id": OWNER, "node_type": "evidence"},
    }
    chunk_record = {
        "element_id": chunk_element,
        "record_type": "node",
        "labels": ["ContentChunk"],
        "properties": {"id": CHUNK, "owner_id": OWNER, "node_type": "content_chunk"},
    }
    edge_record = {
        "element_id": edge_element,
        "record_type": "relationship",
        "type": "EVIDENCE_FROM",
        "start_node_element_id": evidence_element,
        "end_node_element_id": chunk_element,
        "properties": {"id": edge_element},
    }
    psql(
        "INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records,applied) "
        "VALUES('nodes-999','nodes',repeat('a',64),1,2,true); "
        f"INSERT INTO nebula_graph.nodes(element_id,import_chunk_id,raw_line) VALUES "
        f"({literal(evidence_element)},'nodes-999',{literal(json.dumps(evidence_record, sort_keys=True, separators=(',', ':')))}), "
        f"({literal(chunk_element)},'nodes-999',{literal(json.dumps(chunk_record, sort_keys=True, separators=(',', ':')))}); "
        "INSERT INTO nebula_graph.import_chunks(id,kind,content_hash,bytes,records,applied) "
        "VALUES('relationships-999','relationships',repeat('b',64),1,1,true); "
        f"INSERT INTO nebula_graph.relationships(element_id,import_chunk_id,source_element_id,target_element_id,raw_line) "
        f"VALUES({literal(edge_element)},'relationships-999',{literal(evidence_element)},"
        f"{literal(chunk_element)},{literal(json.dumps(edge_record, sort_keys=True, separators=(',', ':')))});"
    )

    connection = pg8000.dbapi.connect(
        host="127.0.0.1", port=port, user="postgres", database="postgres", timeout=5,
    )
    try:
        cursor = connection.cursor()
        graph = SimpleNamespace(
            _nodes={EVIDENCE: SimpleNamespace(content_chunk_id=CHUNK)},
            _structural_edges=[],
        )
        PostgresRelationWriteService(cursor, OWNER)._seed_evidence_edges(graph, (EVIDENCE,))
        evidence_edges = [edge for edge in graph._structural_edges if edge[1] == "EVIDENCE_FROM"]
        if len(evidence_edges) != 2 or any(
            edge != (EVIDENCE, "EVIDENCE_FROM", CHUNK) for edge in evidence_edges
        ):
            raise AssertionError("legacy ownerless Evidence edge was not retained safely")
        if len(graph._structural_edges) != 3:
            raise AssertionError("legacy ownerless edge changed unrelated structural references")
    finally:
        connection.close()


def markdown_for(*, hypothesis: str = HYPOTHESIS_QUOTE, external: str = EXTERNAL_QUOTE):
    bodies = ["Synthetic hypothesis: " + hypothesis]
    bodies.extend(["Synthetic supporting note." for _ in range(7)])
    bodies[1] = "External evidence: " + external
    return "\n\n".join(
        f"## {title}\n\n{body}" for title, body in zip(SECTION_TITLES, bodies)
    )


def save_brief(cursor, *, revision: int, brief_id: str, evidence_ids: tuple[str, ...] = ()):
    markdown = markdown_for()
    sections = tuple(
        IdeaBriefSection(index=index, evidence_ids=evidence_ids if index == 1 else ())
        for index in range(8)
    )
    brief = IdeaBriefVersion(
        id=brief_id,
        owner_id=OWNER,
        idea_lineage_root_id=IDEA,
        based_on_idea_id=IDEA,
        revision=revision,
        supersedes_id=f"brief-relation-pg-{revision - 1}" if revision > 1 else None,
        sections=sections,
        report_markdown=markdown,
        egress_policy=EgressPolicy.SHAREABLE,
        created_at=NOW + timedelta(minutes=revision),
        change_reason="synthetic relation writer fixture",
    )
    service = PostgresIdeaBriefWriteService(cursor, OWNER)
    receipt = service.save(
        brief,
        expected_latest_revision=revision - 1 if revision > 1 else None,
        idempotency_key=f"brief-write-{revision}",
        actor="synthetic-integration-test",
    )
    return brief, receipt


def processor_for(cursor):
    brief_writer = PostgresIdeaBriefWriteService(cursor, OWNER)
    return RelationCandidateJobProcessor(
        jobs=PostgresFounderGraphJobStore(cursor, owner_id=OWNER),
        writes=PostgresRelationWriteService(cursor, OWNER),
        brief_store=PostgresIdeaBriefStore(brief_writer),
        worker_id="synthetic-relation-worker",
    )


def manifest(brief: IdeaBriefVersion, *, basis: str, target_id: str = ASSET,
             evidence_ids: tuple[str, ...] = (), quote: str = EXTERNAL_QUOTE):
    return {
        "version": 1,
        "idea_id": IDEA,
        "candidates": [{
            "source_id": IDEA,
            "target_id": target_id,
            "predicate": "REUSES",
            "basis": basis,
            "support": {"quote": quote},
            "evidence_ids": list(evidence_ids),
        }],
    }


def counts(cursor):
    cursor.execute(
        "SELECT (SELECT count(*) FROM nebula_graph.runtime_nodes),"
        "(SELECT count(*) FROM nebula_graph.runtime_relationships),"
        "(SELECT count(*) FROM nebula_graph.runtime_receipts),"
        "(SELECT count(*) FROM nebula_graph.aggregate_snapshots)"
    )
    return tuple(cursor.fetchone())


def assertion_rows(cursor):
    cursor.execute(
        "SELECT record::text FROM nebula_graph.read_nodes n "
        "WHERE n.record->'properties'->>'owner_id'=%s "
        "AND (n.record->'labels') ? 'RelationAssertion' "
        "ORDER BY n.record->'properties'->>'revision'",
        (OWNER,),
    )
    result = []
    for (raw,) in cursor.fetchall():
        result.append(json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw))
    return result


def process_brief(cursor, brief: IdeaBriefVersion, raw_manifest):
    processor = processor_for(cursor)
    job_id = FounderGraphJobStore.job_id_for(OWNER, brief.id)
    result = processor.process_specific(job_id, raw_manifest=raw_manifest)
    return job_id, result


def main():
    started = False
    connections = []
    stage = "container"
    try:
        docker(
            "run", "--rm", "-d", "--name", CONTAINER, "--label",
            "nebula.purpose=postgres-relation-write-test",
            "-p", "127.0.0.1::5432", "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
            "postgres:17-alpine",
        )
        started = True
        for _ in range(60):
            if "accepting connections" in docker(
                "exec", CONTAINER, "pg_isready", "-h", "127.0.0.1", "-U", "postgres", check=False,
            ):
                break
            sleep(0.5)
        else:
            raise RuntimeError("isolated PostgreSQL readiness failed")

        stage = "schema and synthetic graph"
        psql("CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN; CREATE ROLE service_role NOLOGIN;")
        for name in (
            "graph-store.sql",
            "graph-reader.sql",
            "graph-runtime.sql",
            "graph-aggregate.sql",
            "graph-runtime-integrity.sql",
        ):
            psql((ROOT / "scripts" / "cloud" / name).read_text(encoding="utf-8"))
        port = int(docker("port", CONTAINER, "5432/tcp").splitlines()[0].rsplit(":", 1)[1])
        connection, cursor = writer_connection(port)
        connections.append(connection)
        seed_graph(cursor)
        connection.commit()
        stage = "foreign-owner Evidence edge rejection"
        verify_foreign_edge_exclusion(port)

        stage = "Brief hypothesis through durable job processor"
        hypothesis_brief, _ = save_brief(
            cursor, revision=1, brief_id="brief-relation-pg-1",
        )
        connection.commit()
        hypothesis_quote = "The current idea can reuse the local workshop asset."
        hypothesis_manifest = manifest(
            hypothesis_brief, basis="brief_hypothesis", quote=hypothesis_quote,
        )
        hypothesis_job_id, hypothesis_result = process_brief(cursor, hypothesis_brief, hypothesis_manifest)
        connection.commit()
        if hypothesis_result is None or hypothesis_result.state is not JobState.SUCCEEDED:
            raise AssertionError(
                "Brief hypothesis job did not complete: "
                f"state={getattr(getattr(hypothesis_result, 'state', None), 'value', None)}, "
                f"error={getattr(hypothesis_result, 'last_error_code', None)}"
            )
        first_assertions = assertion_rows(cursor)
        if len(first_assertions) != 1:
            raise AssertionError("Brief hypothesis did not append exactly one assertion")
        first_payload = first_assertions[0]["properties"]["payload_json"]
        if isinstance(first_payload, str) and hypothesis_quote in first_payload:
            raise AssertionError("Brief quote was copied into a RelationAssertion payload")
        job = PostgresFounderGraphJobStore(cursor, owner_id=OWNER).get(hypothesis_job_id)
        if job is None or job.state is not JobState.SUCCEEDED or not job.candidate_payload_persisted:
            raise AssertionError("Brief hypothesis job receipt is not truthful")

        stage = "external evidence and quote validation"
        external_brief, _ = save_brief(
            cursor,
            revision=2,
            brief_id="brief-relation-pg-2",
            evidence_ids=(EVIDENCE,),
        )
        connection.commit()
        _, external_result = process_brief(
            cursor,
            external_brief,
            manifest(external_brief, basis="external_evidence", evidence_ids=(EVIDENCE,)),
        )
        connection.commit()
        if external_result is None or external_result.state is not JobState.SUCCEEDED:
            raise AssertionError("source-grounded external Evidence job did not complete")
        family = PostgresRelationWriteService(cursor, OWNER).get_relation_assertion_family(
            first_assertions[0]["properties"]["assertion_family_id"]
        )
        if len(family) != 2 or tuple(item.revision for item in family) != (1, 2):
            raise AssertionError("candidate replay did not extend its immutable assertion family")
        if family[0].status is not RelationshipStatus.PROPOSED:
            raise AssertionError("the previous assertion row was mutated during correction")

        before_replay = counts(cursor)
        replay = PostgresRelationWriteService(cursor, OWNER).save_relation_assertion(
            family[-1],
            expected_family_revision=1,
            idempotency_key=f"graph-job:{family[-1].id}",
            actor="nebula_candidate_job_processor",
        )
        if not replay.replayed or counts(cursor) != before_replay:
            raise AssertionError("same-key RelationAssertion replay appended records")
        connection.commit()

        invalid_brief, _ = save_brief(
            cursor, revision=3, brief_id="brief-relation-pg-3", evidence_ids=(EVIDENCE,),
        )
        connection.commit()
        invalid_manifest = manifest(
            invalid_brief, basis="external_evidence", evidence_ids=(), quote=EXTERNAL_QUOTE,
        )
        invalid_job_id = FounderGraphJobStore.job_id_for(OWNER, invalid_brief.id)
        invalid_result = processor_for(cursor).process_specific(invalid_job_id, raw_manifest=invalid_manifest)
        connection.commit()
        if invalid_result is None or invalid_result.last_error_code != "candidate_manifest_invalid":
            raise AssertionError("external Evidence without citation was not rejected")
        if len(assertion_rows(cursor)) != 2:
            raise AssertionError("invalid external Evidence wrote an assertion")
        if counts(cursor)[1] < before_replay[1]:
            raise AssertionError("invalid candidate reduced append-only graph records")

        stage = "private Evidence and superseded endpoint rejection"
        private_brief, _ = save_brief(
            cursor,
            revision=4,
            brief_id="brief-relation-pg-4",
            evidence_ids=(PRIVATE_EVIDENCE,),
        )
        connection.commit()
        private_job_id = FounderGraphJobStore.job_id_for(OWNER, private_brief.id)
        private_result = processor_for(cursor).process_specific(
            private_job_id,
            raw_manifest=manifest(
                private_brief, basis="external_evidence", evidence_ids=(PRIVATE_EVIDENCE,),
            ),
        )
        connection.commit()
        if private_result is None or private_result.last_error_code != "candidate_manifest_invalid":
            raise AssertionError("private Evidence was not rejected")

        old_endpoint_brief, _ = save_brief(
            cursor, revision=5, brief_id="brief-relation-pg-5",
        )
        connection.commit()
        old_endpoint_job_id = FounderGraphJobStore.job_id_for(OWNER, old_endpoint_brief.id)
        old_endpoint_result = processor_for(cursor).process_specific(
            old_endpoint_job_id,
            raw_manifest=manifest(
                old_endpoint_brief,
                basis="brief_hypothesis",
                target_id=OLD_ASSET,
                quote=HYPOTHESIS_QUOTE,
            ),
        )
        connection.commit()
        if old_endpoint_result is None or old_endpoint_result.last_error_code != "candidate_processing_failed":
            raise AssertionError("superseded endpoint was not rejected by the canonical writer")
        if len(assertion_rows(cursor)) != 2:
            raise AssertionError("rejected private or stale candidate wrote an assertion")

        stage = "family compare-and-swap race"
        current_family = PostgresRelationWriteService(cursor, OWNER).get_relation_assertion_family(
            family[0].assertion_family_id,
        )
        latest = current_family[-1]
        connection.commit()
        race_barrier = Barrier(3)

        def compete(identity: str):
            other_connection, other_cursor = writer_connection(port)
            try:
                # The new assertions must be based on the latest saved Brief;
                # the owner lock then serializes this expected-family check.
                quote_start = old_endpoint_brief.report_markdown.index(HYPOTHESIS_QUOTE)
                concurrent = replace(
                    latest,
                    id=identity,
                    revision=latest.revision + 1,
                    supersedes_id=latest.id,
                    basis="brief_hypothesis",
                    evidence_ids=(),
                    based_on_brief_id=old_endpoint_brief.id,
                    based_on_brief_section_index=0,
                    based_on_brief_revision=old_endpoint_brief.revision,
                    based_on_brief_quote_start=quote_start,
                    based_on_brief_quote_end=quote_start + len(HYPOTHESIS_QUOTE),
                )
                race_barrier.wait(timeout=10)
                receipt = PostgresRelationWriteService(other_cursor, OWNER).save_relation_assertion(
                    concurrent,
                    expected_family_revision=latest.revision,
                    idempotency_key=f"relation-race-{identity}",
                    actor="synthetic-integration-test",
                )
                other_connection.commit()
                return "saved", receipt.target_id
            except RevisionConflictError:
                other_connection.rollback()
                return "conflict", None
            finally:
                other_connection.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(compete, "assertion-relation-race-a"),
                pool.submit(compete, "assertion-relation-race-b"),
            ]
            race_barrier.wait(timeout=10)
            outcomes = [future.result(timeout=20) for future in futures]
        if sorted(item[0] for item in outcomes) != ["conflict", "saved"]:
            raise AssertionError("family CAS race did not produce one winner and one conflict")
        connection.commit()
        after_race = PostgresRelationWriteService(cursor, OWNER).get_relation_assertion_family(
            latest.assertion_family_id,
        )
        if tuple(item.revision for item in after_race) != (1, 2, 3):
            raise AssertionError("family CAS winner did not append exactly one immutable revision")
        if family[0].status is not RelationshipStatus.PROPOSED:
            raise AssertionError("CAS changed the original assertion object")

        stage = "savepoint rollback after relationship insert failure"
        rollback_assertion = replace(
            after_race[-1],
            id="assertion-relation-trigger-failure",
            revision=4,
            supersedes_id=after_race[-1].id,
            predicate=RelationType.DEPENDS_ON,
            assertion_family_id="family-relation-trigger-failure",
            evidence_ids=(),
            basis="brief_hypothesis",
            based_on_brief_id=old_endpoint_brief.id,
            based_on_brief_revision=old_endpoint_brief.revision,
            based_on_brief_section_index=0,
            based_on_brief_quote_start=markdown_for().index(HYPOTHESIS_QUOTE),
            based_on_brief_quote_end=markdown_for().index(HYPOTHESIS_QUOTE) + len(HYPOTHESIS_QUOTE),
        )
        # A different family is a new relation; it cannot supersede a relation
        # with identical endpoints/predicate. Use a distinct asset endpoint.
        rollback_assertion = replace(
            rollback_assertion,
            target_id=NEW_ASSET,
            target_kind=NodeType.ASSET,
            revision=1,
            supersedes_id=None,
        )
        psql("""
            CREATE FUNCTION nebula_graph.reject_synthetic_relation_edge() RETURNS trigger
            LANGUAGE plpgsql AS $test$
            BEGIN
              IF NEW.record->>'type' IN ('ASSERTS_FROM','ASSERTS_TO','EVIDENCED_BY','SUPERSEDES')
                 AND NEW.record->>'start_node_element_id' IS NOT NULL
                 AND EXISTS (SELECT 1 FROM nebula_graph.read_nodes n
                   WHERE n.element_id=NEW.record->>'start_node_element_id'
                     AND n.record->'properties'->>'id'='assertion-relation-trigger-failure') THEN
                RAISE EXCEPTION 'synthetic relation edge failure';
              END IF;
              RETURN NEW;
            END
            $test$;
            CREATE TRIGGER reject_synthetic_relation_edge
              BEFORE INSERT ON nebula_graph.runtime_relationships
              FOR EACH ROW EXECUTE FUNCTION nebula_graph.reject_synthetic_relation_edge();
        """)
        before_rollback = counts(cursor)
        try:
            PostgresRelationWriteService(cursor, OWNER).save_relation_assertion(
                rollback_assertion,
                expected_family_revision=None,
                idempotency_key="relation-rollback-trigger",
                actor="synthetic-integration-test",
            )
            raise AssertionError("synthetic relationship insert failure did not abort the writer")
        except GraphWriteError:
            connection.commit()
        if counts(cursor) != before_rollback:
            raise AssertionError("failed relation write left a partial node, edge, audit, or receipt")

        stage = "final append-only projection checks"
        rows = assertion_rows(cursor)
        if len(rows) != 3:
            raise AssertionError("only successful writes should remain in the assertion projection")
        cursor.execute(
            "SELECT count(*) FROM nebula_graph.read_relationships r "
            "JOIN nebula_graph.read_nodes s ON s.element_id=r.source_element_id "
            "WHERE s.record->'properties'->>'owner_id'=%s "
            "AND s.record->'properties'->>'node_type'='relation_assertion' "
            "AND r.record->>'type' IN ('ASSERTS_FROM','ASSERTS_TO','EVIDENCED_BY','SUPERSEDES')",
            (OWNER,),
        )
        if cursor.fetchone()[0] < 7:
            raise AssertionError("canonical structural assertion edges are missing")
        stage = "legacy ownerless Evidence edge compatibility"
        verify_legacy_ownerless_edge_inclusion(port)
        last = counts(cursor)
        print(
            "isolated PostgreSQL 17 RelationAssertion writer: PASS "
            f"(runtime nodes={last[0]}, runtime relationships={last[1]}, "
            f"receipts={last[2]}, aggregate snapshots={last[3]}, "
            "hypothesis/external evidence/replay/CAS/rollback checked)"
        )
    except Exception as error:
        print(
            f"isolated PostgreSQL RelationAssertion writer: FAIL ({stage}; "
            f"{type(error).__name__}: {error})",
            file=sys.stderr,
        )
        raise SystemExit(1)
    finally:
        for connection in connections:
            try:
                connection.close()
            except Exception:
                pass
        if started:
            docker("stop", CONTAINER, check=False)


if __name__ == "__main__":
    main()
