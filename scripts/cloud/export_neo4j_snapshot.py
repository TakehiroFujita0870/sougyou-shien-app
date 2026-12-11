#!/usr/bin/env python3
"""Create and verify a private, lossless Neo4j graph snapshot.

Export reads every node and relationship without owner or visibility filters.
It requires an explicit writer-stop attestation and never prints record data.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any, Iterator


FORMAT_VERSION = "nebula-neo4j-snapshot-v1"
MANIFEST_NAME = "manifest.json"
DATA_FILES = {
    "nodes.jsonl": "nodes",
    "relationships.jsonl": "relationships",
    "indexes.jsonl": "indexes",
    "constraints.jsonl": "constraints",
}
NODE_QUERY = "MATCH (n) RETURN n ORDER BY elementId(n)"
RELATIONSHIP_QUERY = (
    "MATCH (s)-[r]->(t) "
    "RETURN r, elementId(s) AS start_node_element_id, "
    "elementId(t) AS end_node_element_id ORDER BY elementId(r)"
)
INDEX_QUERY = (
    "SHOW INDEXES YIELD name, createStatement "
    "RETURN name, createStatement AS create_statement ORDER BY name"
)
CONSTRAINT_QUERY = (
    "SHOW CONSTRAINTS YIELD name, createStatement "
    "RETURN name, createStatement AS create_statement ORDER BY name"
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_READONLY = os.O_RDONLY


class SnapshotError(RuntimeError):
    """Safe, non-sensitive failure code for snapshot operations."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _canonical_json(value: Any) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError):
        raise SnapshotError("unsupported_snapshot_value") from None


def _property_value(value: Any) -> Any:
    if type(value) in (int, str):
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise SnapshotError("non_finite_float")
        return value
    if type(value) is list:
        if not value:
            return []
        if all(type(item) is str for item in value):
            return value
        if all(type(item) is float and math.isfinite(item) for item in value):
            return value
        if any(type(item) is float and not math.isfinite(item) for item in value):
            raise SnapshotError("non_finite_float")
        raise SnapshotError("unsupported_property_type")
    raise SnapshotError("unsupported_property_type")


def _property_map(entity: Any) -> dict[str, Any]:
    try:
        raw = dict(entity.items())
    except Exception:
        raise SnapshotError("invalid_graph_record") from None
    if any(not isinstance(key, str) for key in raw):
        raise SnapshotError("invalid_graph_record")
    return {key: _property_value(value) for key, value in raw.items()}


def _record_value(record: Any, key: str) -> Any:
    try:
        return record[key]
    except Exception:
        raise SnapshotError("invalid_graph_record") from None


def _node_record(record: Any) -> dict[str, Any]:
    node = _record_value(record, "n")
    element_id = getattr(node, "element_id", None)
    labels = getattr(node, "labels", None)
    if not isinstance(element_id, str) or not element_id or labels is None:
        raise SnapshotError("invalid_graph_record")
    if any(not isinstance(label, str) for label in labels):
        raise SnapshotError("invalid_graph_record")
    return {
        "element_id": element_id,
        "labels": sorted(set(labels)),
        "properties": _property_map(node),
        "record_type": "node",
    }


def _relationship_record(record: Any) -> dict[str, Any]:
    relationship = _record_value(record, "r")
    element_id = getattr(relationship, "element_id", None)
    relationship_type = getattr(relationship, "type", None)
    start_id = _record_value(record, "start_node_element_id")
    end_id = _record_value(record, "end_node_element_id")
    if not all(isinstance(value, str) and value for value in (element_id, relationship_type, start_id, end_id)):
        raise SnapshotError("invalid_graph_record")
    return {
        "element_id": element_id,
        "end_node_element_id": end_id,
        "properties": _property_map(relationship),
        "record_type": "relationship",
        "start_node_element_id": start_id,
        "type": relationship_type,
    }


def _schema_record(record: Any) -> dict[str, Any]:
    name = _record_value(record, "name")
    statement = _record_value(record, "create_statement")
    if not isinstance(name, str) or not name or not isinstance(statement, str) or not statement:
        raise SnapshotError("schema_definition_unavailable")
    return {"create_statement": statement, "name": name}


def _iter_query(tx: Any, query: str) -> Iterator[Any]:
    try:
        yield from tx.run(query)
    except SnapshotError:
        raise
    except Exception:
        raise SnapshotError("database_read_failed") from None


@contextmanager
def _read_transaction(driver: Any, database: str) -> Iterator[Any]:
    session = None
    transaction = None
    try:
        session = driver.session(database=database, default_access_mode="READ")
        transaction = session.begin_transaction()
        yield transaction
        transaction.commit()
    except SnapshotError:
        if transaction is not None:
            try:
                transaction.rollback()
            except Exception:
                pass
        raise
    except Exception:
        if transaction is not None:
            try:
                transaction.rollback()
            except Exception:
                pass
        raise SnapshotError("database_read_failed") from None
    finally:
        if session is not None:
            try:
                session.close()
            except Exception:
                pass


def _value_kind(value: Any) -> str:
    if type(value) is int:
        return "int"
    if type(value) is float:
        return "float"
    if type(value) is str:
        return "string"
    if type(value) is list:
        if not value:
            return "empty-list"
        if all(type(item) is str for item in value):
            return "list<string>"
        if all(type(item) is float for item in value):
            return "list<float>"
    return "unsupported"


def inventory_database(driver: Any, *, database: str = "neo4j") -> dict[str, Any]:
    """Return aggregate labels, edge types, and property value types only."""

    label_counts: Counter[str] = Counter()
    relationship_counts: Counter[str] = Counter()
    value_type_counts: Counter[str] = Counter()
    node_count = 0
    relationship_count = 0
    index_count = 0
    constraint_count = 0
    with _read_transaction(driver, database) as tx:
        for row in _iter_query(tx, NODE_QUERY):
            node = _record_value(row, "n")
            labels = getattr(node, "labels", None)
            if labels is None:
                raise SnapshotError("invalid_graph_record")
            node_count += 1
            label_counts.update(labels)
            try:
                properties = node.items()
                for _, value in properties:
                    value_type_counts[_value_kind(value)] += 1
            except Exception:
                raise SnapshotError("invalid_graph_record") from None
        for row in _iter_query(tx, RELATIONSHIP_QUERY):
            relationship = _record_value(row, "r")
            relationship_type = getattr(relationship, "type", None)
            if not isinstance(relationship_type, str) or not relationship_type:
                raise SnapshotError("invalid_graph_record")
            relationship_count += 1
            relationship_counts[relationship_type] += 1
            try:
                for _, value in relationship.items():
                    value_type_counts[_value_kind(value)] += 1
            except Exception:
                raise SnapshotError("invalid_graph_record") from None
        index_count = sum(1 for _ in _iter_query(tx, INDEX_QUERY))
        constraint_count = sum(1 for _ in _iter_query(tx, CONSTRAINT_QUERY))
    return {
        "counts": {
            "constraints": constraint_count,
            "indexes": index_count,
            "nodes": node_count,
            "relationships": relationship_count,
        },
        "node_label_counts": dict(sorted(label_counts.items())),
        "property_value_type_counts": dict(sorted(value_type_counts.items())),
        "relationship_type_counts": dict(sorted(relationship_counts.items())),
    }


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _check_external_path(path: Path) -> None:
    resolved = path.resolve(strict=False)
    repo = REPOSITORY_ROOT.resolve(strict=False)
    if _is_relative_to(resolved, repo):
        raise SnapshotError("output_inside_repository")
    if any(part.casefold().startswith("onedrive") for part in resolved.parts):
        raise SnapshotError("output_inside_onedrive")
    for name in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
        value = os.environ.get(name)
        if not value:
            continue
        root = Path(value).expanduser().resolve(strict=False)
        if _is_relative_to(resolved, root):
            raise SnapshotError("output_inside_onedrive")


def _reject_symlink_components(path: Path, *, allow_missing_leaf: bool = False) -> None:
    absolute = Path(os.path.abspath(path))
    current = Path(absolute.anchor)
    components = absolute.parts[1:]
    for index, component in enumerate(components):
        current = current / component
        try:
            info = current.lstat()
        except FileNotFoundError:
            if allow_missing_leaf and index == len(components) - 1:
                return
            raise SnapshotError("path_component_missing") from None
        except OSError:
            raise SnapshotError("unsafe_path") from None
        if stat.S_ISLNK(info.st_mode):
            raise SnapshotError("symlink_path")


def _validate_output_target(path: str | Path) -> tuple[Path, str]:
    target = Path(path)
    if not target.is_absolute() or ".." in target.parts or target.name in ("", ".", ".."):
        raise SnapshotError("output_path_must_be_absolute")
    _reject_symlink_components(target.parent)
    if not target.parent.is_dir():
        raise SnapshotError("output_parent_not_directory")
    resolved_parent = target.parent.resolve(strict=True)
    resolved_target = resolved_parent / target.name
    _check_external_path(resolved_target)
    if os.path.lexists(resolved_target):
        raise SnapshotError("output_path_exists")
    return resolved_parent, target.name


def _open_private_output_dir(path: str | Path) -> tuple[int, int, str]:
    parent, name = _validate_output_target(path)
    parent_fd = -1
    output_fd = -1
    try:
        parent_fd = os.open(parent, _READONLY | _DIRECTORY | _NOFOLLOW)
        os.mkdir(name, mode=0o700, dir_fd=parent_fd)
        output_fd = os.open(name, _READONLY | _DIRECTORY | _NOFOLLOW, dir_fd=parent_fd)
        os.fchmod(output_fd, 0o700)
        info = os.fstat(output_fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise SnapshotError("private_directory_required")
        return parent_fd, output_fd, name
    except FileExistsError:
        if parent_fd >= 0:
            os.close(parent_fd)
        raise SnapshotError("output_path_exists") from None
    except SnapshotError:
        if output_fd >= 0:
            os.close(output_fd)
        if parent_fd >= 0:
            try:
                os.rmdir(name, dir_fd=parent_fd)
            except OSError:
                pass
            os.close(parent_fd)
        raise
    except OSError:
        if output_fd >= 0:
            os.close(output_fd)
        if parent_fd >= 0:
            try:
                os.rmdir(name, dir_fd=parent_fd)
            except OSError:
                pass
            os.close(parent_fd)
        raise SnapshotError("output_directory_create_failed") from None


def _write_jsonl(
    directory_fd: int,
    filename: str,
    records: Iterator[dict[str, Any]],
    *,
    order_key: str,
    created_files: list[str],
) -> dict[str, Any]:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW
    try:
        descriptor = os.open(filename, flags, 0o600, dir_fd=directory_fd)
        created_files.append(filename)
        os.fchmod(descriptor, 0o600)
        digest = hashlib.sha256()
        byte_count = 0
        record_count = 0
        prior_key: str | None = None
        with os.fdopen(descriptor, "wb") as stream:
            for record in records:
                key = record.get(order_key)
                if not isinstance(key, str) or not key or (prior_key is not None and key <= prior_key):
                    raise SnapshotError("records_not_unique_or_sorted")
                prior_key = key
                encoded = _canonical_json(record) + b"\n"
                stream.write(encoded)
                digest.update(encoded)
                byte_count += len(encoded)
                record_count += 1
            stream.flush()
            os.fsync(stream.fileno())
    except SnapshotError:
        raise
    except Exception:
        raise SnapshotError("snapshot_write_failed") from None
    return {"bytes": byte_count, "count": record_count, "sha256": digest.hexdigest()}


def _node_records(tx: Any, node_ids: set[str]) -> Iterator[dict[str, Any]]:
    for row in _iter_query(tx, NODE_QUERY):
        record = _node_record(row)
        element_id = record["element_id"]
        if element_id in node_ids:
            raise SnapshotError("duplicate_node_element_id")
        node_ids.add(element_id)
        yield record


def _relationship_records(tx: Any, node_ids: set[str]) -> Iterator[dict[str, Any]]:
    for row in _iter_query(tx, RELATIONSHIP_QUERY):
        record = _relationship_record(row)
        if record["start_node_element_id"] not in node_ids or record["end_node_element_id"] not in node_ids:
            raise SnapshotError("relationship_endpoint_missing")
        yield record


def _schema_records(tx: Any, query: str) -> Iterator[dict[str, Any]]:
    previous: str | None = None
    for row in _iter_query(tx, query):
        record = _schema_record(row)
        if previous is not None and record["name"] <= previous:
            raise SnapshotError("schema_records_not_unique_or_sorted")
        previous = record["name"]
        yield record


def export_snapshot(
    driver: Any,
    output_dir: str | Path,
    *,
    writers_stopped: bool,
    database: str = "neo4j",
) -> dict[str, Any]:
    """Export all Neo4j nodes, relationships, indexes, and constraints."""

    if writers_stopped is not True:
        raise SnapshotError("writers_stopped_attestation_required")
    if not isinstance(database, str) or not database.strip():
        raise SnapshotError("invalid_database_name")

    parent_fd, directory_fd, directory_name = _open_private_output_dir(output_dir)
    created_files: list[str] = []
    try:
        node_ids: set[str] = set()
        file_metadata: dict[str, Any] = {}
        with _read_transaction(driver, database) as tx:
            file_metadata["nodes.jsonl"] = _write_jsonl(
                directory_fd,
                "nodes.jsonl",
                _node_records(tx, node_ids),
                order_key="element_id",
                created_files=created_files,
            )
            file_metadata["relationships.jsonl"] = _write_jsonl(
                directory_fd,
                "relationships.jsonl",
                _relationship_records(tx, node_ids),
                order_key="element_id",
                created_files=created_files,
            )
            file_metadata["indexes.jsonl"] = _write_jsonl(
                directory_fd,
                "indexes.jsonl",
                _schema_records(tx, INDEX_QUERY),
                order_key="name",
                created_files=created_files,
            )
            file_metadata["constraints.jsonl"] = _write_jsonl(
                directory_fd,
                "constraints.jsonl",
                _schema_records(tx, CONSTRAINT_QUERY),
                order_key="name",
                created_files=created_files,
            )

        manifest = {
            "counts": {kind: file_metadata[name]["count"] for name, kind in DATA_FILES.items()},
            "database": database,
            "files": file_metadata,
            "format": FORMAT_VERSION,
            "writers_stopped": True,
        }
        manifest_bytes = _canonical_json(manifest) + b"\n"
        descriptor = os.open(
            MANIFEST_NAME,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        created_files.append(MANIFEST_NAME)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(manifest_bytes)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(directory_fd)
        return manifest["counts"]
    except SnapshotError:
        _remove_partial_snapshot(parent_fd, directory_fd, directory_name, created_files)
        raise
    except Exception:
        _remove_partial_snapshot(parent_fd, directory_fd, directory_name, created_files)
        raise SnapshotError("snapshot_failed") from None
    finally:
        try:
            os.close(directory_fd)
        except OSError:
            pass
        try:
            os.close(parent_fd)
        except OSError:
            pass


def _remove_partial_snapshot(
    parent_fd: int,
    directory_fd: int,
    directory_name: str,
    created_files: Sequence[str],
) -> None:
    for filename in created_files:
        try:
            os.unlink(filename, dir_fd=directory_fd)
        except OSError:
            pass
    try:
        os.rmdir(directory_name, dir_fd=parent_fd)
    except OSError:
        pass


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_json_constant(_: str) -> None:
    raise ValueError("non-finite JSON constant")


def _decode_canonical_line(raw: bytes) -> dict[str, Any]:
    if not raw.endswith(b"\n"):
        raise SnapshotError("invalid_jsonl")
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_strict_object,
            parse_constant=_reject_json_constant,
        )
    except Exception:
        raise SnapshotError("invalid_jsonl") from None
    if not isinstance(value, dict) or _canonical_json(value) + b"\n" != raw:
        raise SnapshotError("noncanonical_jsonl")
    return value


def _validate_manifest(value: Any, raw: bytes) -> dict[str, Any]:
    legacy_fields = {"counts", "files", "format"}
    attested_fields = legacy_fields | {"database", "writers_stopped"}
    if not isinstance(value, dict) or set(value) not in (legacy_fields, attested_fields):
        raise SnapshotError("invalid_manifest")
    if value.get("format") != FORMAT_VERSION or _canonical_json(value) + b"\n" != raw:
        raise SnapshotError("invalid_manifest")
    if set(value) == attested_fields and (
        not isinstance(value["database"], str)
        or not value["database"].strip()
        or value["writers_stopped"] is not True
    ):
        raise SnapshotError("invalid_manifest")
    files = value.get("files")
    counts = value.get("counts")
    if not isinstance(files, dict) or set(files) != set(DATA_FILES):
        raise SnapshotError("invalid_manifest")
    if not isinstance(counts, dict) or set(counts) != set(DATA_FILES.values()):
        raise SnapshotError("invalid_manifest")
    for filename, kind in DATA_FILES.items():
        metadata = files[filename]
        if not isinstance(metadata, dict) or set(metadata) != {"bytes", "count", "sha256"}:
            raise SnapshotError("invalid_manifest")
        for field in ("bytes", "count"):
            if type(metadata[field]) is not int or metadata[field] < 0:
                raise SnapshotError("invalid_manifest")
        if not isinstance(metadata["sha256"], str) or not SHA256_RE.fullmatch(metadata["sha256"]):
            raise SnapshotError("invalid_manifest")
        if type(counts[kind]) is not int or counts[kind] != metadata["count"]:
            raise SnapshotError("invalid_manifest")
    return value


def _verify_private_directory(path: str | Path) -> tuple[int, Path]:
    directory = Path(path)
    if not directory.is_absolute():
        raise SnapshotError("snapshot_path_must_be_absolute")
    _reject_symlink_components(directory)
    resolved = directory.resolve(strict=True)
    _check_external_path(resolved)
    try:
        directory_fd = os.open(resolved, _READONLY | _DIRECTORY | _NOFOLLOW)
    except OSError:
        raise SnapshotError("unsafe_snapshot_directory") from None
    info = os.fstat(directory_fd)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        os.close(directory_fd)
        raise SnapshotError("private_directory_required")
    return directory_fd, resolved


def _read_private_file(directory_fd: int, filename: str) -> tuple[bytes, os.stat_result]:
    try:
        descriptor = os.open(filename, _READONLY | _NOFOLLOW, dir_fd=directory_fd)
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            os.close(descriptor)
            raise SnapshotError("private_file_required")
        with os.fdopen(descriptor, "rb") as stream:
            return stream.read(), info
    except SnapshotError:
        raise
    except OSError:
        raise SnapshotError("snapshot_file_unavailable") from None


def verify_snapshot(snapshot_dir: str | Path) -> dict[str, Any]:
    """Verify hashes, counts, ordering, property values, and edge endpoints offline."""

    directory_fd, _ = _verify_private_directory(snapshot_dir)
    try:
        expected_names = set(DATA_FILES) | {MANIFEST_NAME}
        if set(os.listdir(directory_fd)) != expected_names:
            raise SnapshotError("unexpected_snapshot_files")
        manifest_raw, _ = _read_private_file(directory_fd, MANIFEST_NAME)
        try:
            manifest_value = json.loads(
                manifest_raw.decode("utf-8"),
                object_pairs_hook=_strict_object,
                parse_constant=_reject_json_constant,
            )
        except Exception:
            raise SnapshotError("invalid_manifest") from None
        manifest = _validate_manifest(manifest_value, manifest_raw)
        node_ids: set[str] = set()
        summaries: dict[str, Any] = {}
        for filename, kind in DATA_FILES.items():
            raw, _ = _read_private_file(directory_fd, filename)
            metadata = manifest["files"][filename]
            if len(raw) != metadata["bytes"] or hashlib.sha256(raw).hexdigest() != metadata["sha256"]:
                raise SnapshotError("snapshot_hash_mismatch")
            lines = raw.splitlines(keepends=True)
            if len(lines) != metadata["count"]:
                raise SnapshotError("snapshot_count_mismatch")
            prior: str | None = None
            for line in lines:
                record = _decode_canonical_line(line)
                if kind == "nodes":
                    if set(record) != {"element_id", "labels", "properties", "record_type"} or record["record_type"] != "node":
                        raise SnapshotError("invalid_node_record")
                    element_id = record["element_id"]
                    labels = record["labels"]
                    if not isinstance(element_id, str) or not element_id or not isinstance(labels, list):
                        raise SnapshotError("invalid_node_record")
                    if labels != sorted(set(labels)) or any(not isinstance(item, str) for item in labels):
                        raise SnapshotError("invalid_node_record")
                    _validate_properties(record["properties"])
                    key = element_id
                    if key in node_ids:
                        raise SnapshotError("duplicate_node_element_id")
                    node_ids.add(key)
                elif kind == "relationships":
                    if set(record) != {
                        "element_id", "end_node_element_id", "properties",
                        "record_type", "start_node_element_id", "type",
                    } or record["record_type"] != "relationship":
                        raise SnapshotError("invalid_relationship_record")
                    key = record["element_id"]
                    if not all(isinstance(record[field], str) and record[field] for field in (
                        "element_id", "start_node_element_id", "end_node_element_id", "type",
                    )):
                        raise SnapshotError("invalid_relationship_record")
                    _validate_properties(record["properties"])
                else:
                    if set(record) != {"create_statement", "name"}:
                        raise SnapshotError("invalid_schema_record")
                    key = record["name"]
                    if not isinstance(key, str) or not key or not isinstance(record["create_statement"], str):
                        raise SnapshotError("invalid_schema_record")
                if prior is not None and key <= prior:
                    raise SnapshotError("records_not_unique_or_sorted")
                prior = key
            summaries[kind] = len(lines)
        relationships_raw, _ = _read_private_file(directory_fd, "relationships.jsonl")
        for line in relationships_raw.splitlines():
            relationship = _decode_canonical_line(line + b"\n")
            if (
                relationship["start_node_element_id"] not in node_ids
                or relationship["end_node_element_id"] not in node_ids
            ):
                raise SnapshotError("relationship_endpoint_missing")
        if summaries != manifest["counts"]:
            raise SnapshotError("snapshot_count_mismatch")
        return summaries
    finally:
        os.close(directory_fd)


def _validate_properties(properties: Any) -> None:
    if not isinstance(properties, dict) or any(not isinstance(key, str) for key in properties):
        raise SnapshotError("invalid_property_map")
    for value in properties.values():
        _property_value(value)


def _connect_driver() -> tuple[Any, Any]:
    backend_path = str(REPOSITORY_ROOT / "backend")
    if backend_path not in sys.path:
        sys.path.insert(0, backend_path)
    try:
        from nebula.founder_graph_runtime import close_neo4j_driver, create_neo4j_driver_from_env

        return create_neo4j_driver_from_env(), close_neo4j_driver
    except Exception:
        raise SnapshotError("database_connection_failed") from None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    inventory = commands.add_parser("inventory", help="read aggregate graph type counts only")
    inventory.add_argument("--database")
    export = commands.add_parser("export", help="write a private full snapshot")
    export.add_argument("--database")
    export.add_argument("--output-dir", type=Path, required=True)
    export.add_argument("--writers-stopped", action="store_true")
    verify = commands.add_parser("verify", help="verify a snapshot without connecting to Neo4j")
    verify.add_argument("--snapshot-dir", type=Path, required=True)
    return parser


def _database_name(value: str | None) -> str:
    name = value if value is not None else os.environ.get("NEBULA_NEO4J_DATABASE", "neo4j")
    if not isinstance(name, str) or not name.strip() or len(name) > 128:
        raise SnapshotError("invalid_database_name")
    return name.strip()


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "verify":
            counts = verify_snapshot(args.snapshot_dir)
            print(json.dumps({"status": "verified", "counts": counts}, sort_keys=True, separators=(",", ":")))
            return 0
        if args.command == "export" and not args.writers_stopped:
            raise SnapshotError("writers_stopped_attestation_required")
        driver, close_driver = _connect_driver()
        try:
            database = _database_name(args.database)
            if args.command == "inventory":
                result = inventory_database(driver, database=database)
                print(json.dumps(result, sort_keys=True, separators=(",", ":")))
                return 0
            counts = export_snapshot(
                driver,
                args.output_dir,
                writers_stopped=args.writers_stopped,
                database=database,
            )
            print(json.dumps({"status": "exported", "counts": counts}, sort_keys=True, separators=(",", ":")))
            return 0
        finally:
            try:
                close_driver(driver)
            except Exception:
                pass
    except SnapshotError as error:
        print(f"snapshot_failed:{error.code}", file=sys.stderr)
        return 1
    except Exception:
        print("snapshot_failed:unexpected_error", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
