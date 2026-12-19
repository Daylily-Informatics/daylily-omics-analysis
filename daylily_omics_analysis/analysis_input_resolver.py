"""Resolve DayOA's JSON record collections into analysis-unit input rows.

This module is deliberately provider-neutral and side-effect free.  It accepts
already-loaded operator-supplied manifest rows, validates the relationships
needed by the workflow, and returns an in-memory projection.  It does not open,
copy, link, stage, or modify any referenced sequencing input.  In particular,
immutable source paths remain references to their original mounted locations;
combining inputs never copies them to NVMe.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

from daylily_omics_analysis.analysis_downsampling import (
    normalize_subsample_fraction,
    normalize_ultima_cram_subsample_fraction,
)
from daylily_omics_analysis.manifest_contract import (
    ManifestContractError,
    ULTIMA_NATIVE_PROVENANCE,
    DERIVED_DATASET_PROVENANCE,
    DIRECT_SAMPLE_PROVENANCE,
    sequencing_input_provenance_kind,
    validate_sequencing_input_provenance,
    validate_sequencing_input_source,
)


MANIFEST_NAMES = (
    "specimens.tsv",
    "samples.tsv",
    "libraries.tsv",
    "sequencing_inputs.tsv",
    "analysis_units.tsv",
    "analysis_unit_inputs.tsv",
)

PRIMARY_KEYS: Mapping[str, tuple[str, ...]] = {
    "specimens.tsv": ("SPECIMEN_ID",),
    "samples.tsv": ("SAMPLEID",),
    "libraries.tsv": ("LIBRARY_ID",),
    "sequencing_inputs.tsv": ("SEQUENCING_INPUT_UID",),
    "analysis_units.tsv": ("ANALYSIS_UNIT_UID",),
    "analysis_unit_inputs.tsv": (
        "ANALYSIS_UNIT_UID",
        "SEQUENCING_INPUT_UID",
    ),
}

REQUIRED_FIELDS: Mapping[str, tuple[str, ...]] = {
    "specimens.tsv": ("SPECIMEN_ID", "SUBJECT_EUID"),
    "samples.tsv": ("SAMPLEID", "SPECIMEN_ID"),
    "libraries.tsv": ("LIBRARY_ID", "SAMPLEID"),
    "sequencing_inputs.tsv": (
        "SEQUENCING_INPUT_UID",
        "LIBRARY_ID",
        "MODALITY",
        "LAYOUT",
    ),
    "analysis_units.tsv": ("ANALYSIS_UNIT_UID", "SAMPLEID"),
    "analysis_unit_inputs.tsv": (
        "ANALYSIS_UNIT_UID",
        "SEQUENCING_INPUT_UID",
        "ROLE",
        "INPUT_ORDINAL",
    ),
}

ROLE_INPUT_SCALARS = (
    "RUNID",
    "EXPERIMENTID",
    "LANEID",
    "BARCODEID",
    "SEQ_PLATFORM",
    "SEQ_VENDOR",
)
ROLE_LIBRARY_SCALARS = ("LIBPREP", "LIBRARY_EUID", "AMPLIFICATION_TYPE")
LEGACY_SR_SCALARS = ROLE_INPUT_SCALARS + ROLE_LIBRARY_SCALARS

SR_REFERENCE_FIELDS = (
    "ILMN_R1_PATH",
    "ILMN_R2_PATH",
    "UG_R1_PATH",
    "UG_R2_PATH",
    "ULTIMA_CRAM",
    "ROCHE_BAM",
    "SR_VCF_PATH",
)
LR_REFERENCE_FIELDS = (
    "PACBIO_R1_PATH",
    "PACBIO_R2_PATH",
    "ONT_R1_PATH",
    "ONT_R2_PATH",
    "ONT_BAM",
    "ONT_CRAM",
    "PB_BAM",
    "LR_VCF_PATH",
)

# These fields describe an explicitly declared source alignment.  They must
# travel with the source path when six-manifest resolution builds the workflow
# row; otherwise downstream source-native QC sees a CRAM but loses its aligner.
ROLE_SOURCE_ALIGNMENT_METADATA_FIELDS = {
    "sr": (
        "ULTIMA_CRAM_ALIGNER",
        "ULTIMA_CRAM_SNV_CALLER",
        "ROCHE_BAM_ALIGNER",
        "ROCHE_BAM_SNV_CALLER",
    ),
    "lr": (
        "ONT_CRAM_ALIGNER",
        "ONT_CRAM_SNV_CALLER",
        "PB_BAM_ALIGNER",
        "PB_BAM_SNV_CALLER",
        "ONT_BAM_ALIGNER",
        "ONT_BAM_SNV_CALLER",
    ),
}
MULTI_REFERENCE_FIELDS = {
    "ILMN_R1_PATH",
    "ILMN_R2_PATH",
    "UG_R1_PATH",
    "UG_R2_PATH",
    "PACBIO_R1_PATH",
    "PACBIO_R2_PATH",
    "ONT_R1_PATH",
    "ONT_R2_PATH",
}
BLANK_VALUES = {"", "na", "none", "null"}


class AnalysisInputResolutionError(ValueError):
    """Raised when a six-manifest set cannot be resolved unambiguously."""


@dataclass(frozen=True)
class ResolvedSequencingInput:
    """One explicitly ordered sequencing input in an analysis unit."""

    analysis_unit_uid: str
    sequencing_input_uid: str
    library_id: str | None
    sample_id: str
    specimen_id: str
    role: str
    input_ordinal: int
    sequencing_input: Mapping[str, str]
    library: Mapping[str, str] | None

    def receipt_record(self) -> dict[str, object]:
        """Return the provider-neutral ordered record used in projections."""

        return {
            "input_ordinal": self.input_ordinal,
            "role": self.role,
            "sequencing_input_uid": self.sequencing_input_uid,
            "library_id": self.library_id,
            "sample_id": self.sample_id,
            "specimen_id": self.specimen_id,
            "sequencing_input": dict(self.sequencing_input),
            "library": dict(self.library) if self.library is not None else None,
            "library_euid": self.library.get("LIBRARY_EUID", "") if self.library is not None else None,
            "source_provenance_kind": sequencing_input_provenance_kind(self.sequencing_input),
            "physical_library_status": "resolved" if self.library is not None else "unknown",
        }


@dataclass(frozen=True)
class ResolvedAnalysisUnit:
    """An analysis unit and its authoritative ordered input structures."""

    analysis_unit_uid: str
    analysis_id: str
    sample_id: str
    specimen_id: str
    inputs: tuple[ResolvedSequencingInput, ...]
    workflow_row: Mapping[str, str]

    @property
    def sr_inputs(self) -> tuple[ResolvedSequencingInput, ...]:
        return tuple(item for item in self.inputs if item.role == "sr")

    @property
    def lr_inputs(self) -> tuple[ResolvedSequencingInput, ...]:
        return tuple(item for item in self.inputs if item.role == "lr")


def _as_rows(
    manifests: Mapping[str, Sequence[Mapping[str, str]]] | object,
) -> Mapping[str, Sequence[Mapping[str, str]]]:
    """Accept A3's ManifestSet or its raw ``rows`` mapping without coupling."""

    rows = getattr(manifests, "rows", manifests)
    if not isinstance(rows, Mapping):
        raise AnalysisInputResolutionError(
            "manifest input must be a mapping or expose a rows mapping"
        )
    missing = [name for name in MANIFEST_NAMES if name not in rows]
    if missing:
        raise AnalysisInputResolutionError(
            f"missing required manifest row sets: {missing}"
        )
    return rows


def _required_text(
    row: Mapping[str, str], field: str, *, manifest_name: str, row_number: int
) -> str:
    if field not in row:
        raise AnalysisInputResolutionError(
            f"{manifest_name} row {row_number} is missing required field {field}"
        )
    value = row[field]
    if not isinstance(value, str):
        raise AnalysisInputResolutionError(
            f"{manifest_name} row {row_number} field {field} must be text"
        )
    if value.lower() in BLANK_VALUES:
        raise AnalysisInputResolutionError(
            f"{manifest_name} row {row_number} field {field} is blank"
        )
    if value != value.strip():
        raise AnalysisInputResolutionError(
            f"{manifest_name} row {row_number} field {field} has leading or "
            "trailing whitespace; DayOA never rewrites identifiers"
        )
    if any(character in value for character in ("\t", "\n", "\r", ",")):
        raise AnalysisInputResolutionError(
            f"{manifest_name} row {row_number} field {field} contains an "
            "unsupported delimiter"
        )
    return value


def _copy_rows(
    rows: Sequence[Mapping[str, str]], *, manifest_name: str
) -> tuple[dict[str, str], ...]:
    if isinstance(rows, (str, bytes)) or not isinstance(rows, Sequence):
        raise AnalysisInputResolutionError(
            f"{manifest_name} rows must be an ordered sequence"
        )
    if not rows and manifest_name != "libraries.tsv":
        raise AnalysisInputResolutionError(f"{manifest_name} has no data rows")
    copied: list[dict[str, str]] = []
    for row_number, row in enumerate(rows, start=2):
        if not isinstance(row, Mapping):
            raise AnalysisInputResolutionError(
                f"{manifest_name} row {row_number} is not a mapping"
            )
        copied.append(dict(row))
    return tuple(copied)


def _unique_index(
    rows: Sequence[Mapping[str, str]],
    *,
    manifest_name: str,
    key_fields: Sequence[str],
) -> dict[tuple[str, ...], Mapping[str, str]]:
    index: dict[tuple[str, ...], Mapping[str, str]] = {}
    for row_number, row in enumerate(rows, start=2):
        key = tuple(
            _required_text(
                row, field, manifest_name=manifest_name, row_number=row_number
            )
            for field in key_fields
        )
        if key in index:
            rendered = ", ".join(
                f"{field}={value!r}" for field, value in zip(key_fields, key)
            )
            raise AnalysisInputResolutionError(
                f"{manifest_name} contains duplicate key ({rendered})"
            )
        index[key] = row
    return index


def _require_all_fields(
    rows: Sequence[Mapping[str, str]], *, manifest_name: str, allow_reference_ont_fastq=False
) -> None:
    for row_number, row in enumerate(rows, start=2):
        for field in REQUIRED_FIELDS[manifest_name]:
            if manifest_name == "sequencing_inputs.tsv" and field == "LIBRARY_ID":
                try:
                    validate_sequencing_input_provenance(row, allow_reference_ont_fastq=allow_reference_ont_fastq)
                except ManifestContractError as exc:
                    raise AnalysisInputResolutionError(str(exc)) from exc
                if sequencing_input_provenance_kind(row) in DIRECT_SAMPLE_PROVENANCE:
                    continue
            _required_text(
                row, field, manifest_name=manifest_name, row_number=row_number
            )


def _require_fk(
    *,
    child_rows: Sequence[Mapping[str, str]],
    child_manifest: str,
    child_field: str,
    parent_index: Mapping[tuple[str, ...], Mapping[str, str]],
    parent_manifest: str,
) -> None:
    for row_number, row in enumerate(child_rows, start=2):
        value = _required_text(
            row,
            child_field,
            manifest_name=child_manifest,
            row_number=row_number,
        )
        if (value,) not in parent_index:
            raise AnalysisInputResolutionError(
                f"{child_manifest} row {row_number} {child_field}={value!r} "
                f"has no parent in {parent_manifest}"
            )


def _referenced_values(rows: Sequence[Mapping[str, str]], field: str) -> set[str]:
    return {str(row[field]) for row in rows}


def _require_all_referenced(
    *,
    parent_rows: Sequence[Mapping[str, str]],
    parent_field: str,
    parent_manifest: str,
    child_rows: Sequence[Mapping[str, str]],
    child_field: str,
    child_manifest: str,
) -> None:
    referenced = _referenced_values(child_rows, child_field)
    unreferenced = [
        str(row[parent_field])
        for row in parent_rows
        if str(row[parent_field]) not in referenced
    ]
    if unreferenced:
        raise AnalysisInputResolutionError(
            f"{parent_manifest} contains unreferenced {parent_field} value(s) "
            f"{unreferenced}; every entity must participate in the analysis graph "
            f"through {child_manifest}.{child_field}"
        )


def _parse_ordinal(value: str, *, analysis_unit_uid: str) -> int:
    if not value.isascii() or not value.isdigit() or value.startswith("0"):
        raise AnalysisInputResolutionError(
            f"analysis_unit_inputs.tsv ANALYSIS_UNIT_UID={analysis_unit_uid!r} "
            f"has non-canonical INPUT_ORDINAL={value!r}; use positive decimal "
            "integers without signs or leading zeroes"
        )
    ordinal = int(value)
    if ordinal < 1:
        raise AnalysisInputResolutionError(
            f"analysis_unit_inputs.tsv ANALYSIS_UNIT_UID={analysis_unit_uid!r} "
            "requires INPUT_ORDINAL >= 1"
        )
    return ordinal


def _is_blank(value: object) -> bool:
    return not isinstance(value, str) or value.lower() in BLANK_VALUES


def ont_solo_alignment_lanes(rows: Iterable[Mapping[str, str]]) -> dict[str, set[str]]:
    """Return the native ONT producers supported by each projected analysis unit."""
    by_unit = {}
    for row in rows:
        unit = row["analysis_unit_uid"]
        lanes = set()
        if not _is_blank(row.get("ONT_CRAM")) and row.get("ONT_CRAM_ALIGNER") == "ont":
            lanes.add("ont")
        if not _is_blank(row.get("ONT_R1_PATH")) or (
            not _is_blank(row.get("ONT_BAM")) and row.get("ONT_BAM_ALIGNER") == "sentmm2ont"
        ):
            lanes.add("sentmm2ont")
        if not lanes:
            raise AnalysisInputResolutionError(
                f"ONT Solo analysis unit {unit} requires ONT FASTQ, "
                "a sentmm2ont unaligned BAM, or an ont prealigned CRAM"
            )
        by_unit[unit] = lanes
    return by_unit


def _scalar_projection(
    inputs: Sequence[ResolvedSequencingInput],
    field: str,
    *,
    entity: str,
    analysis_unit_uid: str,
    role: str,
) -> tuple[str, str]:
    if entity == "sequencing_input":
        values = [item.sequencing_input.get(field, "") for item in inputs]
    elif entity == "library":
        values = [item.library.get(field, "") if item.library is not None else "" for item in inputs]
    else:  # pragma: no cover - internal programming guard
        raise AssertionError(entity)
    if any(not isinstance(value, str) for value in values):
        raise AnalysisInputResolutionError(
            f"ANALYSIS_UNIT_UID={analysis_unit_uid!r} {role} field {field} must be text"
        )
    distinct = [value for value in dict.fromkeys(values) if not _is_blank(value)]
    # The singular field is populated only when unambiguous. The explicit
    # plural field and ordered input JSON retain every supplied value without
    # silently selecting one lane/library or encoding a list in a scalar cell.
    singular = distinct[0] if len(distinct) == 1 else ""
    if entity == "library" and any(item.library is None for item in inputs):
        singular = ""
    return singular, ",".join(distinct)


def _split_reference_cell(
    value: object, *, analysis_unit_uid: str, input_uid: str, field: str
) -> tuple[str, ...]:
    if not isinstance(value, str):
        raise AnalysisInputResolutionError(
            f"ANALYSIS_UNIT_UID={analysis_unit_uid!r} input {input_uid!r} "
            f"field {field} must be text"
        )
    if value.lower() in BLANK_VALUES:
        return ()
    parts = tuple(value.split(","))
    if any(part.lower() in BLANK_VALUES or part != part.strip() for part in parts):
        raise AnalysisInputResolutionError(
            f"ANALYSIS_UNIT_UID={analysis_unit_uid!r} input {input_uid!r} "
            f"field {field} has a blank or whitespace-normalized source reference"
        )
    return parts


def _aggregate_references(
    inputs: Sequence[ResolvedSequencingInput],
    field: str,
    *,
    analysis_unit_uid: str,
) -> str:
    references: list[str] = []
    for item in inputs:
        references.extend(
            _split_reference_cell(
                item.sequencing_input.get(field, ""),
                analysis_unit_uid=analysis_unit_uid,
                input_uid=item.sequencing_input_uid,
                field=field,
            )
        )
    duplicates = sorted(
        {reference for reference in references if references.count(reference) > 1}
    )
    if duplicates:
        raise AnalysisInputResolutionError(
            f"ANALYSIS_UNIT_UID={analysis_unit_uid!r} field {field} repeats "
            f"immutable source reference(s) {duplicates}"
        )
    if field not in MULTI_REFERENCE_FIELDS and len(references) > 1:
        if field == "ULTIMA_CRAM":
            # The typed ordered collection owns multi-CRAM inputs; never put a
            # comma-separated collection in the historical scalar path.
            return ""
        raise AnalysisInputResolutionError(
            f"ANALYSIS_UNIT_UID={analysis_unit_uid!r} field {field} resolves to "
            f"multiple source artifacts {references}; this scalar input cannot be "
            "combined implicitly"
        )
    return ",".join(references)


def _aggregate_source_alignment_metadata(
    inputs: Sequence[ResolvedSequencingInput], field: str, *, analysis_unit_uid: str
) -> str:
    values = _ordered_unique(
        str(item.sequencing_input.get(field, "")).strip()
        for item in inputs
        if not _is_blank(item.sequencing_input.get(field, ""))
    )
    if len(values) > 1:
        if field == "ULTIMA_CRAM_SNV_CALLER":
            return ""  # Per-source native caller metadata remains in input JSON.
        raise AnalysisInputResolutionError(
            f"ANALYSIS_UNIT_UID={analysis_unit_uid!r} field {field} resolves to "
            f"multiple declared source-alignment metadata values {list(values)!r}; "
            "this scalar metadata cannot be combined implicitly"
        )
    return values[0] if values else ""


def _reject_opposite_role_references(item: ResolvedSequencingInput) -> None:
    opposite = LR_REFERENCE_FIELDS if item.role == "sr" else SR_REFERENCE_FIELDS
    populated = [
        field
        for field in opposite
        if not _is_blank(item.sequencing_input.get(field, ""))
    ]
    if populated:
        raise AnalysisInputResolutionError(
            f"ANALYSIS_UNIT_UID={item.analysis_unit_uid!r} input "
            f"{item.sequencing_input_uid!r} ROLE={item.role!r} has opposite-role "
            f"source field(s) {populated}"
        )


def _ordered_unique(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(values))


WORKFLOW_ANALYSIS_UNIT_COMPONENT_RE = re.compile(r"[A-Za-z0-9_-]+")
_CROCKFORD_BASE32_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"
_CROCKFORD_TOKEN_LENGTH = 14
_CROCKFORD_TOKEN_BITS = _CROCKFORD_TOKEN_LENGTH * 5
_CROCKFORD_ID_DOMAIN = b"dayoa-analysis-unit-id/v1\x00"
ANALYSIS_UNIT_UID_FROM_EUID = "external-sample-id+analysis-unit-euid/v1"
ANALYSIS_UNIT_UID_FROM_CANONICAL_DIGEST = (
    "external-sample-id+crockford-sha256-70/v1"
)


def construct_analysis_unit_id(
    *,
    sample_id: str,
    specimen_id: str,
    library_ids: Sequence[str],
    analysis_id: str,
) -> str:
    """Construct the canonical source-grain identity retained in resolved metadata."""

    components = (sample_id, specimen_id, *library_ids, analysis_id)
    if not library_ids:
        raise AnalysisInputResolutionError(
            f"analysis {analysis_id!r} resolves to no physical LIBRARY_ID values"
        )
    invalid = [
        value
        for value in components
        if not isinstance(value, str)
        or WORKFLOW_ANALYSIS_UNIT_COMPONENT_RE.fullmatch(value) is None
    ]
    if invalid:
        raise AnalysisInputResolutionError(
            "analysis-unit identity components must contain only ASCII letters, "
            "digits, hyphens, and underscores; dots are not allowed and values "
            f"are never rewritten; invalid values={invalid}"
        )
    return "-".join(components)


def construct_native_analysis_unit_id(
    *, sample_id: str, specimen_id: str, inputs: Sequence[ResolvedSequencingInput],
    analysis_id: str,
) -> str:
    """Versioned local source identity for an AU with unresolved physical prep.

    This identifier is not an EUID. The canonical JSON retains typed input
    boundaries; known-library AUs continue to use the unchanged v1 identity.
    """

    payload = {
        "schema": "dayoa-native-source-analysis-unit/v1", "sample_id": sample_id,
        "specimen_id": specimen_id, "analysis_id": analysis_id,
        "inputs": [
            {"uid": item.sequencing_input_uid, "ordinal": item.input_ordinal,
             "provenance_kind": sequencing_input_provenance_kind(item.sequencing_input),
             "library_id": item.library_id}
            for item in inputs
        ],
    }
    prefix = "native-source-v1-"
    if any(sequencing_input_provenance_kind(item.sequencing_input) == DERIVED_DATASET_PROVENANCE for item in inputs):
        payload["schema"] = "dayoa-derived-source-analysis-unit/v1"
        prefix = "derived-source-v1-"
        for record, item in zip(payload["inputs"], inputs):
            if sequencing_input_provenance_kind(item.sequencing_input) == DERIVED_DATASET_PROVENANCE:
                record["dataset"] = {field: item.sequencing_input[field] for field in (
                    "SOURCE_DATASET_ID", "SOURCE_DATASET_URI", "SOURCE_DATASET_SHA256"
                )}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return prefix + hashlib.sha256(encoded).hexdigest()


def _workflow_identity_component(
    value: object,
    *,
    field: str,
    blank_value: str,
) -> str:
    """Return one explicit workflow-ID component without rewriting input text."""

    if _is_blank(value):
        return blank_value
    if (
        not isinstance(value, str)
        or WORKFLOW_ANALYSIS_UNIT_COMPONENT_RE.fullmatch(value) is None
    ):
        raise AnalysisInputResolutionError(
            f"{field} must be blank or contain only ASCII letters, digits, and "
            "hyphens and underscores when used in the workflow analysis-unit identifier; "
            f"received {value!r}"
        )
    return value


def _crockford_base32_70bit_token(canonical_analysis_unit_id: str) -> str:
    """Return the versioned lowercase Crockford Base32 token for one canonical ID."""

    if (
        not isinstance(canonical_analysis_unit_id, str)
        or WORKFLOW_ANALYSIS_UNIT_COMPONENT_RE.fullmatch(canonical_analysis_unit_id)
        is None
    ):
        raise AnalysisInputResolutionError(
            "canonical_analysis_unit_id must contain only ASCII letters, digits, "
            "hyphens, and underscores"
        )
    digest = hashlib.sha256(
        _CROCKFORD_ID_DOMAIN + canonical_analysis_unit_id.encode("utf-8")
    ).digest()
    value = int.from_bytes(digest, byteorder="big") >> (
        len(digest) * 8 - _CROCKFORD_TOKEN_BITS
    )
    encoded = ["0"] * _CROCKFORD_TOKEN_LENGTH
    for index in range(_CROCKFORD_TOKEN_LENGTH - 1, -1, -1):
        encoded[index] = _CROCKFORD_BASE32_ALPHABET[value & 31]
        value >>= 5
    if value:  # pragma: no cover - internal fixed-width guard
        raise AssertionError("Crockford token did not fit its fixed width")
    return "".join(encoded)


def construct_workflow_analysis_unit_id(
    *,
    canonical_analysis_unit_id: str,
    external_sample_id: object,
    analysis_unit_euid: object,
) -> tuple[str, str]:
    """Build the short workflow AU and declare the identity algorithm used.

    An upstream producer may supply a stable analysis-unit EUID; it is used
    verbatim after safe-identifier validation. Otherwise the existing,
    canonical source-grain ID is represented by a fixed-width Crockford digest.
    """

    external_component = _workflow_identity_component(
        external_sample_id,
        field="EXTERNAL_SAMPLE_ID",
        blank_value="na",
    )
    supplied_euid = _workflow_identity_component(
        analysis_unit_euid,
        field="ANALYSIS_UNIT_EUID",
        blank_value="",
    )
    if supplied_euid:
        return (
            f"{external_component}-{supplied_euid}",
            ANALYSIS_UNIT_UID_FROM_EUID,
        )
    return (
        f"{external_component}-{_crockford_base32_70bit_token(canonical_analysis_unit_id)}",
        ANALYSIS_UNIT_UID_FROM_CANONICAL_DIGEST,
    )


def _json_records(inputs: Sequence[ResolvedSequencingInput]) -> str:
    return json.dumps(
        [item.receipt_record() for item in inputs],
        sort_keys=True,
        separators=(",", ":"),
    )


def _merge_entity_row(
    target: dict[str, str],
    source: Mapping[str, str],
    *,
    source_label: str,
    allowed_equal: set[str],
) -> None:
    for field, value in source.items():
        if field not in target:
            target[field] = value
            continue
        if field in allowed_equal and target[field] == value:
            continue
        raise AnalysisInputResolutionError(
            f"flattened analysis row has overlapping field {field!r} from "
            f"{source_label}; each manifest column must have one owning grain"
        )


def _project_workflow_row(
    *,
    analysis_unit: Mapping[str, str],
    sample: Mapping[str, str],
    specimen: Mapping[str, str],
    inputs: tuple[ResolvedSequencingInput, ...],
) -> dict[str, str]:
    analysis_unit_uid = str(analysis_unit["ANALYSIS_UNIT_UID"])
    workflow_row = dict(analysis_unit)
    _merge_entity_row(
        workflow_row,
        sample,
        source_label="samples.tsv",
        allowed_equal={"SAMPLEID"},
    )
    _merge_entity_row(
        workflow_row,
        specimen,
        source_label="specimens.tsv",
        allowed_equal={"SPECIMEN_ID"},
    )

    sr_inputs = tuple(item for item in inputs if item.role == "sr")
    lr_inputs = tuple(item for item in inputs if item.role == "lr")
    all_input_uids = tuple(item.sequencing_input_uid for item in inputs)
    all_library_ids = _ordered_unique(item.library_id for item in inputs if item.library_id is not None)
    unresolved_library = any(item.library is None for item in inputs)
    if unresolved_library:
        canonical_analysis_unit_id = construct_native_analysis_unit_id(
            sample_id=str(sample["SAMPLEID"]), specimen_id=str(specimen["SPECIMEN_ID"]),
            inputs=inputs, analysis_id=analysis_unit_uid,
        )
    else:
        canonical_analysis_unit_id = construct_analysis_unit_id(
            sample_id=str(sample["SAMPLEID"]), specimen_id=str(specimen["SPECIMEN_ID"]),
            library_ids=all_library_ids, analysis_id=analysis_unit_uid,
        )
    runtime_analysis_unit_id, runtime_analysis_unit_id_algorithm = (
        construct_workflow_analysis_unit_id(
            canonical_analysis_unit_id=canonical_analysis_unit_id,
            external_sample_id=sample.get("EXTERNAL_SAMPLE_ID", ""),
            analysis_unit_euid=analysis_unit.get("ANALYSIS_UNIT_EUID", ""),
        )
    )
    workflow_row["ANALYSIS_ID"] = analysis_unit_uid
    workflow_row["ANALYSIS_UNIT_UID"] = runtime_analysis_unit_id
    workflow_row["CANONICAL_ANALYSIS_UNIT_ID"] = canonical_analysis_unit_id
    workflow_row["CANONICAL_ANALYSIS_UNIT_ID_ALGORITHM"] = (
        "native-source/v1" if unresolved_library else "physical-library/v1"
    )
    if any(sequencing_input_provenance_kind(item.sequencing_input) == DERIVED_DATASET_PROVENANCE for item in inputs):
        workflow_row["CANONICAL_ANALYSIS_UNIT_ID_ALGORITHM"] = "derived-source/v1"
    workflow_row["PHYSICAL_LIBRARY_STATUS"] = "unknown" if unresolved_library else "resolved"
    workflow_row["ANALYSIS_UNIT_UID_ALGORITHM"] = (
        runtime_analysis_unit_id_algorithm
    )
    all_library_euids = _ordered_unique(
        str(item.library.get("LIBRARY_EUID", ""))
        for item in inputs
        if item.library is not None and not _is_blank(item.library.get("LIBRARY_EUID", ""))
    )

    workflow_row.update(
        {
            "SEQUENCING_INPUT_UIDS": ",".join(all_input_uids),
            "LIBRARY_IDS": ",".join(all_library_ids),
            "LIBRARY_EUIDS": ",".join(all_library_euids),
            "RESOLVED_INPUTS_JSON": _json_records(inputs),
        }
    )

    for role, role_inputs in (("sr", sr_inputs), ("lr", lr_inputs)):
        prefix = role.upper()
        workflow_row[f"{prefix}_SEQUENCING_INPUT_UIDS"] = ",".join(
            item.sequencing_input_uid for item in role_inputs
        )
        workflow_row[f"{prefix}_LIBRARY_IDS"] = ",".join(
            _ordered_unique(item.library_id for item in role_inputs if item.library_id is not None)
        )
        workflow_row[f"{prefix}_INPUTS_JSON"] = _json_records(role_inputs)
        for field in ROLE_INPUT_SCALARS:
            singular, plural = _scalar_projection(
                role_inputs,
                field,
                entity="sequencing_input",
                analysis_unit_uid=analysis_unit_uid,
                role=role,
            )
            workflow_row[f"{prefix}_{field}"] = singular
            workflow_row[f"{prefix}_{field}S"] = plural
        for field in ROLE_LIBRARY_SCALARS:
            singular, plural = _scalar_projection(
                role_inputs,
                field,
                entity="library",
                analysis_unit_uid=analysis_unit_uid,
                role=role,
            )
            workflow_row[f"{prefix}_{field}"] = singular
            workflow_row[f"{prefix}_{field}S"] = plural

    for field in SR_REFERENCE_FIELDS:
        value = _aggregate_references(
            sr_inputs, field, analysis_unit_uid=analysis_unit_uid
        )
        workflow_row[f"SR_{field}"] = value
        workflow_row[field] = value
    for field in LR_REFERENCE_FIELDS:
        value = _aggregate_references(
            lr_inputs, field, analysis_unit_uid=analysis_unit_uid
        )
        workflow_row[f"LR_{field}"] = value
        workflow_row[field] = value

    ultima_inputs = tuple(
        item for item in sr_inputs if not _is_blank(item.sequencing_input.get("ULTIMA_CRAM", ""))
    )
    if len(ultima_inputs) > 1 and any(
        item.sequencing_input.get("ULTIMA_CRAM_ALIGNER") != "ug" for item in ultima_inputs
    ):
        raise AnalysisInputResolutionError("pooled Ultima CRAM inputs require ULTIMA_CRAM_ALIGNER=ug")
    if ultima_inputs and len(ultima_inputs) != len(sr_inputs):
        raise AnalysisInputResolutionError("native Ultima CRAM inputs cannot be pooled with other short-read layouts")
    workflow_row["ULTIMA_INPUTS_JSON"] = _json_records(ultima_inputs)

    for role, role_inputs in (("sr", sr_inputs), ("lr", lr_inputs)):
        for field in ROLE_SOURCE_ALIGNMENT_METADATA_FIELDS[role]:
            workflow_row[field] = _aggregate_source_alignment_metadata(
                role_inputs,
                field,
                analysis_unit_uid=analysis_unit_uid,
            )

    for field in LEGACY_SR_SCALARS:
        workflow_row[field] = ""
    workflow_row["SEQUENCING_INPUT_UID"] = ""
    workflow_row["LIBRARY_ID"] = all_library_ids[0] if len(all_library_ids) == 1 and not unresolved_library else ""
    workflow_row["LIBRARY_EUID"] = (
        all_library_euids[0] if len(all_library_euids) == 1 and not unresolved_library else ""
    )
    if len(sr_inputs) == 1:
        only_sr = sr_inputs[0]
        for field in ROLE_INPUT_SCALARS:
            workflow_row[field] = str(only_sr.sequencing_input.get(field, ""))
        for field in ROLE_LIBRARY_SCALARS:
            workflow_row[field] = str(only_sr.library.get(field, "")) if only_sr.library is not None else ""
        workflow_row["SEQUENCING_INPUT_UID"] = only_sr.sequencing_input_uid

    return workflow_row


def resolve_analysis_units(
    manifests: Mapping[str, Sequence[Mapping[str, str]]] | object,
) -> tuple[ResolvedAnalysisUnit, ...]:
    """Validate and resolve the six manifests in manifest-defined order.

    ``manifests`` may be A3's ``ManifestSet`` or its raw ``rows`` mapping.
    Analysis-unit output order follows ``analysis_units.tsv``.  Input order
    follows positive contiguous ``INPUT_ORDINAL`` values, independent of the
    physical order of join rows.
    """

    supplied = _as_rows(manifests)
    rows = {
        name: _copy_rows(supplied[name], manifest_name=name) for name in MANIFEST_NAMES
    }
    for manifest_name in MANIFEST_NAMES:
        _require_all_fields(rows[manifest_name], manifest_name=manifest_name,
                            allow_reference_ont_fastq=getattr(manifests, "allow_reference_ont_fastq", False))
    native_rows = tuple(
        row for row in rows["sequencing_inputs.tsv"]
        if sequencing_input_provenance_kind(row) in DIRECT_SAMPLE_PROVENANCE
    )
    physical_rows = tuple(
        row for row in rows["sequencing_inputs.tsv"]
        if sequencing_input_provenance_kind(row) not in DIRECT_SAMPLE_PROVENANCE
    )
    if not rows["libraries.tsv"] and physical_rows:
        raise AnalysisInputResolutionError("header-only libraries.tsv requires every input to explicitly declare direct sample provenance")

    indexes = {
        name: _unique_index(
            rows[name], manifest_name=name, key_fields=PRIMARY_KEYS[name]
        )
        for name in MANIFEST_NAMES
    }

    _require_fk(
        child_rows=rows["samples.tsv"],
        child_manifest="samples.tsv",
        child_field="SPECIMEN_ID",
        parent_index=indexes["specimens.tsv"],
        parent_manifest="specimens.tsv",
    )
    _require_fk(
        child_rows=rows["libraries.tsv"],
        child_manifest="libraries.tsv",
        child_field="SAMPLEID",
        parent_index=indexes["samples.tsv"],
        parent_manifest="samples.tsv",
    )
    _require_fk(
        child_rows=physical_rows,
        child_manifest="sequencing_inputs.tsv",
        child_field="LIBRARY_ID",
        parent_index=indexes["libraries.tsv"],
        parent_manifest="libraries.tsv",
    )
    _require_fk(
        child_rows=native_rows, child_manifest="sequencing_inputs.tsv", child_field="SAMPLEID",
        parent_index=indexes["samples.tsv"], parent_manifest="samples.tsv",
    )
    _require_fk(
        child_rows=rows["analysis_units.tsv"],
        child_manifest="analysis_units.tsv",
        child_field="SAMPLEID",
        parent_index=indexes["samples.tsv"],
        parent_manifest="samples.tsv",
    )
    _require_fk(
        child_rows=rows["analysis_unit_inputs.tsv"],
        child_manifest="analysis_unit_inputs.tsv",
        child_field="ANALYSIS_UNIT_UID",
        parent_index=indexes["analysis_units.tsv"],
        parent_manifest="analysis_units.tsv",
    )
    _require_fk(
        child_rows=rows["analysis_unit_inputs.tsv"],
        child_manifest="analysis_unit_inputs.tsv",
        child_field="SEQUENCING_INPUT_UID",
        parent_index=indexes["sequencing_inputs.tsv"],
        parent_manifest="sequencing_inputs.tsv",
    )

    _require_all_referenced(
        parent_rows=rows["specimens.tsv"],
        parent_field="SPECIMEN_ID",
        parent_manifest="specimens.tsv",
        child_rows=rows["samples.tsv"],
        child_field="SPECIMEN_ID",
        child_manifest="samples.tsv",
    )
    _require_all_referenced(
        parent_rows=rows["samples.tsv"],
        parent_field="SAMPLEID",
        parent_manifest="samples.tsv",
        child_rows=(*rows["libraries.tsv"], *native_rows),
        child_field="SAMPLEID",
        child_manifest="libraries.tsv",
    )
    _require_all_referenced(
        parent_rows=rows["libraries.tsv"],
        parent_field="LIBRARY_ID",
        parent_manifest="libraries.tsv",
        child_rows=physical_rows,
        child_field="LIBRARY_ID",
        child_manifest="sequencing_inputs.tsv",
    )
    _require_all_referenced(
        parent_rows=rows["sequencing_inputs.tsv"],
        parent_field="SEQUENCING_INPUT_UID",
        parent_manifest="sequencing_inputs.tsv",
        child_rows=rows["analysis_unit_inputs.tsv"],
        child_field="SEQUENCING_INPUT_UID",
        child_manifest="analysis_unit_inputs.tsv",
    )
    _require_all_referenced(
        parent_rows=rows["analysis_units.tsv"],
        parent_field="ANALYSIS_UNIT_UID",
        parent_manifest="analysis_units.tsv",
        child_rows=rows["analysis_unit_inputs.tsv"],
        child_field="ANALYSIS_UNIT_UID",
        child_manifest="analysis_unit_inputs.tsv",
    )

    sample_index = indexes["samples.tsv"]
    specimen_index = indexes["specimens.tsv"]
    library_index = indexes["libraries.tsv"]
    input_index = indexes["sequencing_inputs.tsv"]
    input_modalities: dict[str, str] = {}
    input_source_kinds: dict[str, str] = {}
    for input_row in rows["sequencing_inputs.tsv"]:
        input_uid = str(input_row["SEQUENCING_INPUT_UID"])
        try:
            source_kind, modality, _layout = validate_sequencing_input_source(
                input_row
            )
        except ManifestContractError as exc:
            raise AnalysisInputResolutionError(str(exc)) from exc
        input_modalities[input_uid] = modality
        input_source_kinds[input_uid] = source_kind

    joins_by_unit: dict[str, list[tuple[int, Mapping[str, str]]]] = {}
    ordinal_keys: set[tuple[str, int]] = set()
    for row_number, join_row in enumerate(rows["analysis_unit_inputs.tsv"], start=2):
        analysis_unit_uid = str(join_row["ANALYSIS_UNIT_UID"])
        role = str(join_row["ROLE"])
        if role not in {"sr", "lr"}:
            raise AnalysisInputResolutionError(
                f"analysis_unit_inputs.tsv row {row_number} ROLE={role!r}; "
                "expected exact 'sr' or 'lr'"
            )
        input_uid = str(join_row["SEQUENCING_INPUT_UID"])
        if role != input_modalities[input_uid]:
            raise AnalysisInputResolutionError(
                f"analysis_unit_inputs.tsv row {row_number} ROLE={role!r} for "
                f"{input_uid!r} must equal declared MODALITY="
                f"{input_modalities[input_uid]!r}"
            )
        ordinal = _parse_ordinal(
            str(join_row["INPUT_ORDINAL"]),
            analysis_unit_uid=analysis_unit_uid,
        )
        ordinal_key = (analysis_unit_uid, ordinal)
        if ordinal_key in ordinal_keys:
            raise AnalysisInputResolutionError(
                f"analysis_unit_inputs.tsv contains duplicate INPUT_ORDINAL "
                f"{ordinal} for ANALYSIS_UNIT_UID={analysis_unit_uid!r}"
            )
        ordinal_keys.add(ordinal_key)
        joins_by_unit.setdefault(analysis_unit_uid, []).append((ordinal, join_row))

    resolved_units: list[ResolvedAnalysisUnit] = []
    runtime_id_sources: dict[str, str] = {}
    for analysis_unit in rows["analysis_units.tsv"]:
        analysis_unit_uid = str(analysis_unit["ANALYSIS_UNIT_UID"])
        ordered_join_rows = sorted(
            joins_by_unit[analysis_unit_uid], key=lambda item: item[0]
        )
        actual_ordinals = [item[0] for item in ordered_join_rows]
        expected_ordinals = list(range(1, len(ordered_join_rows) + 1))
        if actual_ordinals != expected_ordinals:
            raise AnalysisInputResolutionError(
                f"ANALYSIS_UNIT_UID={analysis_unit_uid!r} INPUT_ORDINAL values "
                f"must be contiguous 1..N; found {actual_ordinals}"
            )

        resolved_inputs: list[ResolvedSequencingInput] = []
        for ordinal, join_row in ordered_join_rows:
            input_uid = str(join_row["SEQUENCING_INPUT_UID"])
            input_row = input_index[(input_uid,)]
            if sequencing_input_provenance_kind(input_row) in DIRECT_SAMPLE_PROVENANCE:
                library_id = None
                library_row = None
                sample_id = str(input_row["SAMPLEID"])
            else:
                library_id = str(input_row["LIBRARY_ID"])
                library_row = library_index[(library_id,)]
                sample_id = str(library_row["SAMPLEID"])
            sample_row = sample_index[(sample_id,)]
            specimen_id = str(sample_row["SPECIMEN_ID"])
            resolved_input = ResolvedSequencingInput(
                analysis_unit_uid=analysis_unit_uid,
                sequencing_input_uid=input_uid,
                library_id=library_id,
                sample_id=sample_id,
                specimen_id=specimen_id,
                role=str(join_row["ROLE"]),
                input_ordinal=ordinal,
                sequencing_input=dict(input_row),
                library=dict(library_row) if library_row is not None else None,
            )
            _reject_opposite_role_references(resolved_input)
            resolved_inputs.append(resolved_input)

        sample_ids = _ordered_unique(item.sample_id for item in resolved_inputs)
        if len(sample_ids) != 1:
            raise AnalysisInputResolutionError(
                f"ANALYSIS_UNIT_UID={analysis_unit_uid!r} crosses SAMPLEID values "
                f"{list(sample_ids)}; one analysis unit must resolve to exactly one sample"
            )
        declared_sample_id = str(analysis_unit["SAMPLEID"])
        if sample_ids[0] != declared_sample_id:
            raise AnalysisInputResolutionError(
                f"ANALYSIS_UNIT_UID={analysis_unit_uid!r} declares "
                f"SAMPLEID={declared_sample_id!r} but its selected physical "
                f"libraries resolve to SAMPLEID={sample_ids[0]!r}"
            )
        specimen_ids = _ordered_unique(item.specimen_id for item in resolved_inputs)
        if len(specimen_ids) != 1:  # defensive consequence of the sample invariant
            raise AnalysisInputResolutionError(
                f"ANALYSIS_UNIT_UID={analysis_unit_uid!r} crosses SPECIMEN_ID values "
                f"{list(specimen_ids)}"
            )

        sample_id = sample_ids[0]
        specimen_id = specimen_ids[0]
        resolved_tuple = tuple(resolved_inputs)
        if any(sequencing_input_provenance_kind(item.sequencing_input) == ULTIMA_NATIVE_PROVENANCE for item in resolved_tuple):
            try:
                normalize_subsample_fraction(
                    analysis_unit.get("ULTIMA_SUBSAMPLE_PCT"), field_name="ULTIMA_SUBSAMPLE_PCT"
                )
            except ValueError as exc:
                raise AnalysisInputResolutionError(str(exc)) from exc
        ultima_subsample_fraction = normalize_ultima_cram_subsample_fraction(
            analysis_unit.get("ULTIMA_SUBSAMPLE_PCT")
        )
        if ultima_subsample_fraction is not None and not any(
            input_source_kinds[item.sequencing_input_uid] == "ULTIMA_CRAM"
            for item in resolved_tuple
        ):
            raise AnalysisInputResolutionError(
                f"ANALYSIS_UNIT_UID={analysis_unit_uid!r} has activating "
                f"ULTIMA_SUBSAMPLE_PCT={analysis_unit.get('ULTIMA_SUBSAMPLE_PCT')!r} "
                "but its selected inputs do not include an ULTIMA_CRAM source"
            )
        workflow_row = _project_workflow_row(
            analysis_unit=analysis_unit,
            sample=sample_index[(sample_id,)],
            specimen=specimen_index[(specimen_id,)],
            inputs=resolved_tuple,
        )
        runtime_analysis_unit_id = str(workflow_row["ANALYSIS_UNIT_UID"])
        if previous_analysis_id := runtime_id_sources.get(runtime_analysis_unit_id):
            raise AnalysisInputResolutionError(
                "constructed runtime ANALYSIS_UNIT_UID collision: "
                f"{runtime_analysis_unit_id!r} is produced by source analysis IDs "
                f"{previous_analysis_id!r} and {analysis_unit_uid!r}; the "
                "sample-specimen-ordered-library-analysis union must be unique"
            )
        runtime_id_sources[runtime_analysis_unit_id] = analysis_unit_uid
        resolved_units.append(
            ResolvedAnalysisUnit(
                analysis_unit_uid=runtime_analysis_unit_id,
                analysis_id=analysis_unit_uid,
                sample_id=sample_id,
                specimen_id=specimen_id,
                inputs=resolved_tuple,
                workflow_row=workflow_row,
            )
        )

    return tuple(resolved_units)


def resolve_analysis_unit_rows(
    manifests: Mapping[str, Sequence[Mapping[str, str]]] | object,
) -> tuple[dict[str, str], ...]:
    """Return one deterministic flattened workflow row per analysis unit."""

    return tuple(dict(unit.workflow_row) for unit in resolve_analysis_units(manifests))
