"""Read-group identity contracts shared by DayOA alignment rules."""

from __future__ import annotations

import hashlib
import json
import re


READ_TYPES = frozenset({"SR", "LR"})
_MISSING_VALUES = frozenset({"", "na", "none", "null"})


def _validated_component(value: str, *, field: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a string")
    if value != value.strip() or value.lower() in _MISSING_VALUES:
        raise ValueError(f"{field} must be a non-empty trimmed manifest value")
    if any(character in value for character in "\t\r\n"):
        raise ValueError(f"{field} must not contain SAM field delimiters")
    return value


def manifest_read_group_id(
    external_sample_name: str,
    specimen_euid: str,
    sample_euid: str,
    library_euid: str,
    *,
    read_type: str,
) -> str:
    """Build a stable RG ID from owner-issued manifest lineage."""

    components = (
        _validated_component(
            external_sample_name, field="external_sample_name"
        ),
        _validated_component(specimen_euid, field="specimen_euid"),
        _validated_component(sample_euid, field="sample_euid"),
        _validated_component(library_euid, field="library_euid"),
    )
    if read_type not in READ_TYPES:
        raise ValueError(f"read_type must be one of {sorted(READ_TYPES)}")

    return "_".join((*components, read_type))


def source_manifest_read_group_id(
    specimen_id: str,
    sample_id: str,
    library_ids: tuple[str, ...],
    *,
    read_type: str,
    analysis_unit_uid: str,
) -> str:
    """Build a local RG ID from the resolved AU and read type.

    Declared source lineage remains validated and preserved in the manifests.
    """
    if not library_ids:
        raise ValueError("at least one physical LIBRARY_ID is required")
    _validated_component(specimen_id, field="SPECIMEN_ID")
    _validated_component(sample_id, field="SAMPLEID")
    for value in library_ids:
        _validated_component(value, field="physical LIBRARY_ID")
    if read_type not in READ_TYPES:
        raise ValueError(f"read_type must be one of {sorted(READ_TYPES)}")
    au = _validated_component(analysis_unit_uid, field="analysis_unit_uid")
    identity = f"{au}_{read_type}"
    if len(identity.encode("utf-8")) > 255:
        raise ValueError("AU read-group ID exceeds the 255-byte aligner limit")
    return identity


def derived_manifest_read_group_id(analysis_unit_uid, records, *, read_type):
    """Identify explicit derived inputs without asserting physical libraries."""
    unit = _validated_component(analysis_unit_uid, field="analysis_unit_uid")
    if read_type not in READ_TYPES or not isinstance(records, list) or not records:
        raise ValueError("derived read groups require one explicit nonempty role input list")
    inputs = []
    for record in records:
        source = record["sequencing_input"]
        if (record["source_provenance_kind"] != "derived_sample_dataset"
                or record["role"] != read_type.lower()
                or record["library_id"] is not None or record["library"] is not None):
            raise ValueError("derived read groups require unmixed derived-sample provenance and unknown physical libraries")
        identity = {field: _validated_component(source[field], field=field)
                    for field in ("SEQUENCING_INPUT_UID", "SOURCE_DATASET_ID", "SOURCE_DATASET_URI", "SOURCE_DATASET_SHA256")}
        if re.fullmatch(r"[0-9a-f]{64}", identity["SOURCE_DATASET_SHA256"]) is None:
            raise ValueError("derived dataset SHA-256 must be explicit")
        inputs.append(identity)
    payload = json.dumps({"analysis_unit_uid": unit, "read_type": read_type,
                          "inputs": inputs}, sort_keys=True, separators=(",", ":"))
    return "derived-dataset:" + read_type + ":" + hashlib.sha256(payload.encode()).hexdigest()[:24]
