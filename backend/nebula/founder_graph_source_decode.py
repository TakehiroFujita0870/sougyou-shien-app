"""Strict hydration of Source, SourceRevision, and ContentChunk snapshot rows."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import fields
import hashlib
import json
import math
import re
from typing import Any

from .founder_graph import ContentChunk, NodeType, Source, SourceRevision
from .founder_graph_neo4j_codec import node_properties
from .founder_graph_neo4j_run import (
    _decode_provenance,
    _timestamp,
)


class SourceChainDecodeError(ValueError):
    """A persisted source-chain row is not a canonical owner record."""


_ROW_FIELDS = frozenset({"element_id", "record"})
_ENVELOPE_FIELDS = frozenset({"element_id", "record_type", "labels", "properties"})
_RECORD_TYPES = {
    NodeType.SOURCE.value: (Source, "Source"),
    NodeType.SOURCE_REVISION.value: (SourceRevision, "SourceRevision"),
    NodeType.CONTENT_CHUNK.value: (ContentChunk, "ContentChunk"),
}
_SEARCH_LABEL = "FounderGraphSearchable"
_CHUNK_SCALAR_PROJECTIONS = frozenset({"ordinal", "char_start", "char_end"})
# These are the exact optional projections written by the two embedding
# indexers. Keep this closed: arbitrary unknown properties still fail closed.
_EMBEDDING_PROPERTY_KINDS = {
    "search_embedding": "vector",
    "embedding_content_hash": "hash",
    "embedding_dimensions": "dimensions",
    "embedding_model_id": "model",
    "embedding_model_revision": "model",
    "search_embedding_e5base": "vector",
    "embedding_e5base_content_hash": "hash",
    "embedding_e5base_dimensions": "dimensions",
    "embedding_e5base_model_id": "model",
    "embedding_e5base_model_revision": "model",
}
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON object key")
        value[key] = item
    return value


def _reject_constant(_value: str) -> Any:
    raise ValueError("non-finite JSON value")


def _json_object(raw: str) -> dict[str, Any]:
    value = json.loads(
        raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant,
    )
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value


def _same_json(left: Any, right: Any) -> bool:
    """Compare decoded JSON values while preserving JSON scalar types."""
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return (
            left.keys() == right.keys()
            and all(_same_json(left[key], right[key]) for key in left)
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _same_json(a, b) for a, b in zip(left, right)
        )
    return type(left) is type(right) and left == right


def _validate_embedding_properties(properties: Mapping[str, Any], search_text: str) -> None:
    vectors: dict[str, list[Any]] = {}
    dimensions: dict[str, int] = {}
    for name, kind in _EMBEDDING_PROPERTY_KINDS.items():
        if name not in properties:
            continue
        value = properties[name]
        if kind == "vector":
            if type(value) is not list or any(
                type(item) not in (int, float) or not math.isfinite(item)
                for item in value
            ):
                raise ValueError("invalid embedding vector")
            vectors[name.removeprefix("search_embedding")] = value
        elif kind == "hash":
            if type(value) is not str or _SHA256.fullmatch(value) is None:
                raise ValueError("invalid embedding content hash")
            if value != hashlib.sha256(search_text.encode("utf-8")).hexdigest():
                raise ValueError("stale embedding content hash")
        elif kind == "dimensions":
            if type(value) is not int or value <= 0:
                raise ValueError("invalid embedding dimensions")
            dimensions[name.removeprefix("embedding").removesuffix("_dimensions")] = value
        elif kind == "model":
            if type(value) is not str or not value:
                raise ValueError("invalid embedding model metadata")

    for suffix, vector in vectors.items():
        dimension = dimensions.get(suffix)
        if vector and dimension is not None and len(vector) != dimension:
            raise ValueError("embedding vector dimension mismatch")


def decode_source_chain_record(row: Mapping[str, Any], *, owner_id: str) -> Source | SourceRevision | ContentChunk:
    """Decode one `read_nodes(element_id, record)` row without normalizing its contract.

    Current codec payloads are required. The auxiliary searchable label may be
    absent on earlier source-chain nodes; the concrete type label is mandatory.
    """
    try:
        if not isinstance(row, Mapping) or frozenset(row) != _ROW_FIELDS:
            raise ValueError("invalid read_nodes row fields")
        if type(owner_id) is not str or not owner_id or owner_id != owner_id.strip():
            raise ValueError("invalid expected owner")
        element_id = row["element_id"]
        if type(element_id) is not str or not element_id:
            raise ValueError("invalid Neo4j element id")
        raw_record = row["record"]
        record = _json_object(raw_record) if isinstance(raw_record, str) else raw_record
        if not isinstance(record, Mapping) or frozenset(record) != _ENVELOPE_FIELDS:
            raise ValueError("invalid node record envelope")
        if (
            record["record_type"] != "node"
            or type(record["element_id"]) is not str
            or record["element_id"] != element_id
        ):
            raise ValueError("record identity mismatch")
        raw_labels = record["labels"]
        if (
            not isinstance(raw_labels, list)
            or any(type(label) is not str or not label for label in raw_labels)
            or len(raw_labels) != len(set(raw_labels))
        ):
            raise ValueError("invalid node labels")
        properties = record["properties"]
        if not isinstance(properties, Mapping):
            raise ValueError("invalid node properties")
        node_type = properties.get("node_type")
        specification = _RECORD_TYPES.get(node_type) if type(node_type) is str else None
        if specification is None:
            raise ValueError("unsupported source-chain type")
        value_type, label = specification
        labels = set(raw_labels)
        if labels not in ({label}, {label, _SEARCH_LABEL}):
            raise ValueError("node labels do not match its type")
        if properties.get("owner_id") != owner_id:
            raise ValueError("owner mismatch")
        payload_json = properties.get("payload_json")
        if type(payload_json) is not str:
            raise ValueError("invalid payload JSON")
        payload = _json_object(payload_json)
        if frozenset(payload) != frozenset(field.name for field in fields(value_type)):
            raise ValueError("payload fields do not match the domain type")

        values = dict(payload)
        if value_type is Source:
            values["created_at"] = _timestamp(values["created_at"])
        elif value_type is SourceRevision:
            values["retrieved_at"] = _timestamp(values["retrieved_at"])
        else:
            values["created_at"] = _timestamp(values["created_at"])
        values["provenance"] = _decode_provenance(values["provenance"])
        value = value_type(**values)

        expected = node_properties(value)
        allowed_extras = set(_EMBEDDING_PROPERTY_KINDS)
        if value_type is ContentChunk:
            allowed_extras.update(_CHUNK_SCALAR_PROJECTIONS)
        extras = set(properties) - set(expected)
        if not extras <= allowed_extras:
            raise ValueError("unknown node property")

        base_properties = {key: item for key, item in properties.items() if key not in extras}
        if set(base_properties) != set(expected):
            raise ValueError("node property fields differ from canonical payload")
        if not _same_json(
            {key: item for key, item in base_properties.items() if key != "payload_json"},
            {key: item for key, item in expected.items() if key != "payload_json"},
        ):
            raise ValueError("scalar properties differ from canonical payload")
        expected_payload = _json_object(expected["payload_json"])
        if not _same_json(payload, expected_payload):
            raise ValueError("payload differs from decoded domain value")

        if value_type is ContentChunk:
            for name in _CHUNK_SCALAR_PROJECTIONS & set(properties):
                if type(properties[name]) is not int or properties[name] != getattr(value, name):
                    raise ValueError("chunk scalar projection differs from payload")
        embedding_properties = {
            name: properties[name] for name in _EMBEDDING_PROPERTY_KINDS if name in properties
        }
        _validate_embedding_properties(embedding_properties, expected["search_text"])
        return value
    except SourceChainDecodeError:
        raise
    except Exception:
    except Exception:
        raise SourceChainDecodeError("persisted source-chain record is invalid") from None


__all__ = ["SourceChainDecodeError", "decode_source_chain_record"]
