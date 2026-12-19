"""Typed source access for native Ultima CRAM preparation."""

from __future__ import annotations

import json
from typing import Mapping

from daylily_omics_analysis.manifest_contract import ULTIMA_NATIVE_PROVENANCE


# Ultima preparation and linear calling use this existing Broad CRAM contract.
# QC targeting the canonical no-alt reference must consume the existing
# canonicalized derivative, never reinterpret these CRAM bytes with another ref.
ULTIMA_PREPARED_CRAM_REFERENCE = (
    "/fsx/references/genomic_data/organism_references/H_sapiens/"
    "hg38_broad/Homo_sapiens_assembly38.fasta"
)


def ultima_source_records(row: Mapping[str, object]) -> tuple[dict[str, object], ...]:
    raw = row.get("ULTIMA_INPUTS_JSON", "[]")
    if not isinstance(raw, str):
        raise ValueError("ULTIMA_INPUTS_JSON must be a JSON string")
    records = json.loads(raw)
    if not isinstance(records, list):
        raise ValueError("ULTIMA_INPUTS_JSON must contain an ordered array")
    paths: set[str] = set()
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("sequencing_input"), dict):
            raise ValueError("Ultima input must retain its resolved sequencing-input record")
        source = record["sequencing_input"]
        path = source.get("ULTIMA_CRAM", "")
        if (
            not isinstance(path, str) or not path or path != path.strip() or "," in path
            or source.get("MODALITY") != "sr" or source.get("LAYOUT") != "aligned_cram"
        ):
            raise ValueError("Ultima inputs require one exact native CRAM path per source")
        if path in paths:
            raise ValueError(f"repeated Ultima source CRAM: {path}")
        paths.add(path)
    return tuple(records)


def ultima_requires_pool(row: Mapping[str, object]) -> bool:
    records = ultima_source_records(row)
    return len(records) > 1 or any(
        record.get("source_provenance_kind") == ULTIMA_NATIVE_PROVENANCE
        for record in records
    )
