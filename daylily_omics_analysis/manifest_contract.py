"""Scientific record validation for DayOA's single analysis inputs JSON."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from daylily_omics_analysis.analysis_downsampling import (
    normalize_subsample_fraction,
)


TEST_EUID_PREFIX = "Z-"


MANIFEST_ORDER = (
    "specimens.tsv",
    "samples.tsv",
    "libraries.tsv",
    "sequencing_inputs.tsv",
    "analysis_units.tsv",
    "analysis_unit_inputs.tsv",
)

SPECIMEN_COLUMNS = (
    "SPECIMEN_ID",
    "SPECIMEN_EUID",
    "SUBJECT_EUID",
    "SAMPLESOURCE",
    "SPECIMEN_TYPE",
    "EXTERNAL_SPECIMEN_ID",
    "BIOLOGICAL_SEX",
    "N_X",
    "N_Y",
    "SPECIMEN_COMMENT",
)
SAMPLE_COLUMNS = (
    "SAMPLEID",
    "SAMPLE_EUID",
    "SPECIMEN_ID",
    "SAMPLECLASS",
    "SAMPLE_TYPE",
    "SAMPLEUSE",
    "ORDER_TYPE",
    "CONCORDANCE_CONTROL_PATH",
    "IS_POSITIVE_CONTROL",
    "IS_NEGATIVE_CONTROL",
    "TUM_NRM_SAMPLEID_MATCH",
    "EXTERNAL_SAMPLE_ID",
    "IDDNA_UID",
    "TRUTH_DATA_DIR",
    "SAMPLE_COMMENT",
)
LIBRARY_COLUMNS = (
    "LIBRARY_ID",
    "LIBRARY_EUID",
    "SAMPLEID",
    "LIBPREP",
    "AMPLIFICATION_TYPE",
    "LIBRARY_COMMENT",
)
SEQUENCING_INPUT_COLUMNS = (
    "SEQUENCING_INPUT_UID",
    "POOL_TUBE_EUID",
    "SEQUENCING_RUN_EUID",
    "SOURCE_ARTIFACT_EUID",
    "LIBRARY_ID",
    "SOURCE_PROVENANCE_KIND",
    "SAMPLEID",
    "NATIVE_POOL_ID",
    "SOURCE_DATASET_ID",
    "SOURCE_DATASET_URI",
    "SOURCE_DATASET_SHA256",
    "MODALITY",
    "LAYOUT",
    "RUNID",
    "EXPERIMENTID",
    "LANEID",
    "BARCODEID",
    "SEQ_PLATFORM",
    "SEQ_VENDOR",
    "ILMN_R1_PATH",
    "ILMN_R2_PATH",
    "PACBIO_R1_PATH",
    "PACBIO_R2_PATH",
    "ONT_R1_PATH",
    "ONT_R2_PATH",
    "UG_R1_PATH",
    "UG_R2_PATH",
    "ILMN_TRIM_READ_LENGTH",
    "LONGREADTRIM_READ_LENGTH",
    "LONGREADTRIM_MODE",
    "ONT_BAM",
    "ONT_BAM_ALIGNER",
    "ONT_BAM_SNV_CALLER",
    "ONT_CRAM",
    "ONT_CRAM_ALIGNER",
    "ONT_CRAM_SNV_CALLER",
    "ROCHE_BAM",
    "ROCHE_BAM_ALIGNER",
    "ROCHE_BAM_SNV_CALLER",
    "ROCHE_DOWNSAMPLE_RATIO",
    "ULTIMA_CRAM",
    "ULTIMA_CRAM_ALIGNER",
    "ULTIMA_CRAM_SNV_CALLER",
    "PB_BAM",
    "PB_BAM_ALIGNER",
    "PB_BAM_SNV_CALLER",
    "SR_VCF_PATH",
    "LR_VCF_PATH",
    "SEQUENCING_INPUT_COMMENT",
)
ANALYSIS_UNIT_COLUMNS = (
    "ANALYSIS_UNIT_UID",
    "ANALYSIS_UNIT_EUID",
    "SAMPLEID",
    "DELIVERY_EUID",
    "DELIVERY_PROFILE",
    "CUSTOMER_DELIVERY_ID",
    "SUBSAMPLE_PCT",
    "ILMN_TRIM_READ_LENGTH",
    "ULTIMA_SUBSAMPLE_PCT",
    "ONT_SUBSAMPLE_PCT",
    "ONT_FQ_START_HOUR",
    "ONT_FQ_END_HOUR",
    "ALIGNED_REF_UID",
    "BWA_KMER",
    "DEEP_MODEL",
    "MERGE_SINGLE",
    "ANALYSIS_UNIT_COMMENT",
)
ANALYSIS_UNIT_INPUT_COLUMNS = (
    "ANALYSIS_UNIT_UID",
    "SEQUENCING_INPUT_UID",
    "ROLE",
    "INPUT_ORDINAL",
)

MANIFEST_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "specimens.tsv": SPECIMEN_COLUMNS,
    "samples.tsv": SAMPLE_COLUMNS,
    "libraries.tsv": LIBRARY_COLUMNS,
    "sequencing_inputs.tsv": SEQUENCING_INPUT_COLUMNS,
    "analysis_units.tsv": ANALYSIS_UNIT_COLUMNS,
    "analysis_unit_inputs.tsv": ANALYSIS_UNIT_INPUT_COLUMNS,
}
PRIMARY_KEYS: Mapping[str, tuple[str, ...]] = {
    "specimens.tsv": ("SPECIMEN_ID",),
    "samples.tsv": ("SAMPLEID",),
    "libraries.tsv": ("LIBRARY_ID",),
    "sequencing_inputs.tsv": ("SEQUENCING_INPUT_UID",),
    "analysis_units.tsv": ("ANALYSIS_UNIT_UID",),
    "analysis_unit_inputs.tsv": ("ANALYSIS_UNIT_UID", "INPUT_ORDINAL"),
}
REQUIRED_COLUMNS: Mapping[str, tuple[str, ...]] = {
    "specimens.tsv": (
        "SPECIMEN_ID", "SUBJECT_EUID", "SAMPLESOURCE", "SPECIMEN_TYPE", "BIOLOGICAL_SEX"
    ),
    "samples.tsv": (
        "SAMPLEID",
        "SPECIMEN_ID",
        "SAMPLECLASS",
        "SAMPLE_TYPE",
        "SAMPLEUSE",
        "ORDER_TYPE",
        "CONCORDANCE_CONTROL_PATH",
        "IS_POSITIVE_CONTROL",
        "IS_NEGATIVE_CONTROL",
        "EXTERNAL_SAMPLE_ID",
    ),
    "libraries.tsv": ("LIBRARY_ID", "SAMPLEID", "LIBPREP"),
    "sequencing_inputs.tsv": (
        "SEQUENCING_INPUT_UID",
        "LIBRARY_ID",
        "MODALITY",
        "LAYOUT",
        "RUNID",
        "EXPERIMENTID",
        "LANEID",
        "BARCODEID",
        "SEQ_PLATFORM",
        "SEQ_VENDOR",
    ),
    "analysis_units.tsv": ("ANALYSIS_UNIT_UID", "SAMPLEID"),
    "analysis_unit_inputs.tsv": (
        "ANALYSIS_UNIT_UID",
        "SEQUENCING_INPUT_UID",
        "ROLE",
        "INPUT_ORDINAL",
    ),
}
REQUIRED_NONBLANK_COLUMNS: Mapping[str, tuple[str, ...]] = {
    **REQUIRED_COLUMNS,
    "specimens.tsv": tuple(
        column
        for column in REQUIRED_COLUMNS["specimens.tsv"]
        if column != "BIOLOGICAL_SEX"
    ),
    "samples.tsv": tuple(
        column
        for column in REQUIRED_COLUMNS["samples.tsv"]
        if column != "CONCORDANCE_CONTROL_PATH"
    ),
    "sequencing_inputs.tsv": tuple(
        column for column in REQUIRED_COLUMNS["sequencing_inputs.tsv"]
        if column != "LIBRARY_ID"
    ),
}

IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
WORKFLOW_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
BLANK_VALUES = {"", "na", "none", "null"}
PHYSICAL_LIBRARY_PROVENANCE = "physical_library"
ULTIMA_NATIVE_PROVENANCE = "ultima_native_run_sample"
DERIVED_DATASET_PROVENANCE = "derived_sample_dataset"
DIRECT_SAMPLE_PROVENANCE = frozenset({ULTIMA_NATIVE_PROVENANCE, DERIVED_DATASET_PROVENANCE})
MODALITIES = {"sr", "lr"}
ROLES = MODALITIES
LAYOUTS = {
    "paired_fastq",
    "single_fastq",
    "aligned_bam",
    "aligned_cram",
    "vcf",
}
SOURCE_BUNDLE_CONTRACTS: Mapping[str, tuple[str, str | None, str, str]] = {
    "ILMN_FASTQ": ("ILMN_R1_PATH", "ILMN_R2_PATH", "sr", "fastq"),
    "ULTIMA_FASTQ": ("UG_R1_PATH", "UG_R2_PATH", "sr", "fastq"),
    "ROCHE_BAM": ("ROCHE_BAM", None, "sr", "aligned_bam"),
    "ULTIMA_CRAM": ("ULTIMA_CRAM", None, "sr", "aligned_cram"),
    "SR_VCF": ("SR_VCF_PATH", None, "sr", "vcf"),
    "ONT_FASTQ": ("ONT_R1_PATH", "ONT_R2_PATH", "lr", "fastq"),
    "ONT_BAM": ("ONT_BAM", None, "lr", "aligned_bam"),
    "ONT_CRAM": ("ONT_CRAM", None, "lr", "aligned_cram"),
    "PACBIO_FASTQ": ("PACBIO_R1_PATH", "PACBIO_R2_PATH", "lr", "fastq"),
    "PACBIO_BAM": ("PB_BAM", None, "lr", "aligned_bam"),
    "LR_VCF": ("LR_VCF_PATH", None, "lr", "vcf"),
}


class ManifestContractError(ValueError):
    """Raised when the supplied manifest set is incomplete or inconsistent."""


@dataclass(frozen=True)
class ManifestSet:
    """A validated six-manifest set with deterministic row order."""

    root: Path
    paths: Mapping[str, Path]
    rows: Mapping[str, tuple[dict[str, str], ...]]
    hashes: Mapping[str, str]
    allow_reference_ont_fastq: bool = False




def sequencing_input_provenance_kind(row: Mapping[str, str]) -> str:
    """An omitted discriminator retains the strict physical-library contract."""

    kind = row.get("SOURCE_PROVENANCE_KIND", "")
    if kind == "":
        return PHYSICAL_LIBRARY_PROVENANCE
    if kind not in {PHYSICAL_LIBRARY_PROVENANCE, *DIRECT_SAMPLE_PROVENANCE}:
        raise ManifestContractError(
            f"sequencing input {row.get('SEQUENCING_INPUT_UID', '')!r} has "
            f"unsupported SOURCE_PROVENANCE_KIND={kind!r}"
        )
    return kind


def validate_sequencing_input_provenance(row: Mapping[str, str], *, allow_reference_ont_fastq=False) -> str:
    """Validate an explicit source-to-sample link without inventing a library."""

    kind = sequencing_input_provenance_kind(row)
    label = f"sequencing input {row.get('SEQUENCING_INPUT_UID', '')!r}"
    dataset_fields = ("SOURCE_DATASET_ID", "SOURCE_DATASET_URI", "SOURCE_DATASET_SHA256")
    if kind != DERIVED_DATASET_PROVENANCE and any(row.get(field, "") for field in dataset_fields):
        raise ManifestContractError(f"{label} dataset fields require derived_sample_dataset provenance")
    if kind == DERIVED_DATASET_PROVENANCE:
        for field in ("LIBRARY_ID", "NATIVE_POOL_ID"):
            if row.get(field, "") != "":
                raise ManifestContractError(f"{label} derived provenance requires empty {field}")
        for field in ("SAMPLEID", "SOURCE_DATASET_ID"):
            _require_nonblank(row, field, manifest_name="sequencing_inputs.tsv")
            _require_identifier(row[field], label=f"{label}:{field}")
        if re.fullmatch(r"s3://[^/\s]+/[^\s]+", row.get("SOURCE_DATASET_URI", "")) is None:
            raise ManifestContractError(f"{label} requires an exact S3 provenance object URI")
        if re.fullmatch(r"[0-9a-f]{64}", row.get("SOURCE_DATASET_SHA256", "")) is None:
            raise ManifestContractError(f"{label} requires the provenance object's SHA256")
        source_kind, _, layout = validate_sequencing_input_source(row)
        if source_kind == "ONT_FASTQ" and allow_reference_ont_fastq:
            if (row.get("SEQ_VENDOR") != "ONT" or layout != "single_fastq" or not row.get("SEQUENCING_RUN_EUID")
                    or row.get("SOURCE_ARTIFACT_EUID") != row["SOURCE_DATASET_ID"]):
                raise ManifestContractError(f"{label} requires one original ONT read file, its run and its source prefix")
            return kind
        expected_vendor = {"ILMN_FASTQ": "ILMN", "ONT_CRAM": "ONT", "ULTIMA_CRAM": "ULTIMA"}.get(source_kind)
        if expected_vendor is None or row.get("SEQ_VENDOR") != expected_vendor:
            raise ManifestContractError(f"{label} derived input must be ILMN FASTQ, ONT CRAM or Ultima CRAM")
        if source_kind == "ONT_CRAM" and row.get("ONT_CRAM_ALIGNER") != "ont":
            raise ManifestContractError(f"{label} derived ONT CRAM requires ONT_CRAM_ALIGNER=ont")
        if source_kind == "ULTIMA_CRAM" and row.get("ULTIMA_CRAM_ALIGNER") != "ug":
            raise ManifestContractError(f"{label} derived Ultima CRAM requires ULTIMA_CRAM_ALIGNER=ug")
        return kind
    if kind == PHYSICAL_LIBRARY_PROVENANCE:
        _require_nonblank(row, "LIBRARY_ID", manifest_name="sequencing_inputs.tsv")
        _require_identifier(row.get("LIBRARY_ID", ""), label=f"{label}:LIBRARY_ID")
        if row.get("SAMPLEID", "") != "" or row.get("NATIVE_POOL_ID", "") != "":
            raise ManifestContractError(
                f"{label} physical_library provenance requires empty direct "
                "SAMPLEID and NATIVE_POOL_ID; sample identity comes from libraries.tsv"
            )
        return kind
    if row.get("LIBRARY_ID") != "":
        raise ManifestContractError(f"{label} native provenance requires empty LIBRARY_ID")
    _require_nonblank(row, "SAMPLEID", manifest_name="sequencing_inputs.tsv")
    _require_identifier(row.get("SAMPLEID", ""), label=f"{label}:SAMPLEID")
    for field in ("NATIVE_POOL_ID", "RUNID"):
        value = row.get(field, "")
        if (
            not _nonblank_manifest_value(value)
            or value != value.strip()
            or any(char in value for char in "\t\r\n")
        ):
            raise ManifestContractError(f"{label} requires a nonblank exact {field}")
    expected = {
        "SEQ_VENDOR": "ULTIMA", "MODALITY": "sr", "LAYOUT": "aligned_cram",
        "ULTIMA_CRAM_ALIGNER": "ug",
    }
    for field, value in expected.items():
        if row.get(field) != value:
            raise ManifestContractError(f"{label} native provenance requires {field}={value!r}")
    source_kind, _, _ = validate_sequencing_input_source(row)
    if source_kind != "ULTIMA_CRAM":
        raise ManifestContractError(f"{label} native provenance requires ULTIMA_CRAM only")
    return kind


def sequencing_input_sample_id(
    row: Mapping[str, str], libraries: Mapping[str, Mapping[str, str]]
) -> str:
    if sequencing_input_provenance_kind(row) in DIRECT_SAMPLE_PROVENANCE:
        return row["SAMPLEID"]
    return libraries[row["LIBRARY_ID"]]["SAMPLEID"]


def _key(row: Mapping[str, str], columns: Sequence[str]) -> tuple[str, ...]:
    return tuple(row[column] for column in columns)


def _require_identifier(
    value: str, *, label: str, allow_blank: bool = False, workflow_name: bool = False
) -> None:
    if allow_blank and value.lower() in BLANK_VALUES:
        return
    permitted = WORKFLOW_NAME_RE if workflow_name else IDENTIFIER_RE
    if permitted.fullmatch(value) is None:
        if workflow_name:
            raise ManifestContractError(
                f"unsafe {label} {value!r}; specimen and sample identifiers must start "
                "with an ASCII letter or digit and contain only ASCII letters, digits, "
                "hyphens, and underscores. Correct the identifier at its source."
            )
        raise ManifestContractError(
            f"unsafe {label} {value!r}; identifiers are exact and are never trimmed, "
            "hashed, normalized, or rewritten"
        )


def _require_columns(
    manifest_name: str, columns: Sequence[str], required: Sequence[str]
) -> None:
    missing = sorted(set(required) - set(columns))
    unknown = sorted(set(columns) - set(MANIFEST_COLUMNS[manifest_name]))
    if missing:
        raise ManifestContractError(
            f"{manifest_name} is missing required column(s): {', '.join(missing)}"
        )
    if unknown:
        raise ManifestContractError(
            f"{manifest_name} has unsupported column(s): {', '.join(unknown)}"
        )


def _require_unique(
    manifest_name: str, rows: Sequence[Mapping[str, str]], columns: Sequence[str]
) -> None:
    seen: set[tuple[str, ...]] = set()
    duplicates: set[tuple[str, ...]] = set()
    for row in rows:
        value = _key(row, columns)
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    if duplicates:
        raise ManifestContractError(
            f"{manifest_name} has duplicate key(s) for {list(columns)}: "
            f"{sorted(duplicates)}"
        )


def _require_nonblank(row: Mapping[str, str], column: str, *, manifest_name: str) -> None:
    if row.get(column, "").lower() in BLANK_VALUES:
        raise ManifestContractError(f"{manifest_name} has blank required {column}")


def _nonblank_manifest_value(value: str) -> bool:
    return value.lower() not in BLANK_VALUES


def validate_sequencing_input_source(
    row: Mapping[str, str],
) -> tuple[str, str, str]:
    """Validate and return the exact source kind, modality, and layout.

    ``MODALITY`` and ``LAYOUT`` are declarations, not values inferred for the
    operator.  This function derives the expected values solely to reject a
    declaration that disagrees with the one populated source bundle.
    """

    input_uid = row.get("SEQUENCING_INPUT_UID", "")
    modality = row.get("MODALITY", "")
    layout = row.get("LAYOUT", "")
    if modality not in MODALITIES:
        raise ManifestContractError(
            f"sequencing input {input_uid!r} MODALITY must be one of "
            f"{sorted(MODALITIES)}; observed {modality!r}"
        )
    if layout not in LAYOUTS:
        raise ManifestContractError(
            f"sequencing input {input_uid!r} LAYOUT must be one of "
            f"{sorted(LAYOUTS)}; observed {layout!r}"
        )

    detected = [
        kind
        for kind, (primary, _secondary, _modality, _layout) in (
            SOURCE_BUNDLE_CONTRACTS.items()
        )
        if _nonblank_manifest_value(row.get(primary, ""))
    ]
    orphan_secondaries = [
        secondary
        for primary, secondary, _modality, _layout in SOURCE_BUNDLE_CONTRACTS.values()
        if secondary is not None
        and _nonblank_manifest_value(row.get(secondary, ""))
        and not _nonblank_manifest_value(row.get(primary, ""))
    ]
    if orphan_secondaries:
        raise ManifestContractError(
            f"sequencing input {input_uid!r} has secondary FASTQ path(s) without "
            f"their matching primary path: {sorted(orphan_secondaries)}"
        )
    if len(detected) != 1:
        raise ManifestContractError(
            f"sequencing input {input_uid!r} must declare exactly one source bundle; "
            f"observed {detected}"
        )

    source_kind = detected[0]
    primary, secondary, expected_modality, layout_contract = SOURCE_BUNDLE_CONTRACTS[
        source_kind
    ]
    expected_layout = layout_contract
    if layout_contract == "fastq":
        expected_layout = (
            "paired_fastq"
            if secondary is not None
            and _nonblank_manifest_value(row.get(secondary, ""))
            else "single_fastq"
        )
    if modality != expected_modality or layout != expected_layout:
        raise ManifestContractError(
            f"sequencing input {input_uid!r} declares MODALITY={modality!r}, "
            f"LAYOUT={layout!r}, but its {source_kind} bundle at {primary} requires "
            f"MODALITY={expected_modality!r}, LAYOUT={expected_layout!r}"
        )
    return source_kind, expected_modality, expected_layout


def load_manifest_set(path: str | Path) -> ManifestSet:
    """Load scientific records from one canonical JSON file; TSV inputs are retired."""
    from daylily_omics_analysis.analysis_inputs import load_analysis_inputs
    inputs = load_analysis_inputs(path)
    if inputs.manifests is None:
        raise ManifestContractError("scientific analysis requires controller_analysis_units_inputs.json kind=analysis")
    return inputs.manifests


def validate_manifest_rows(
    records: Mapping[str, Sequence[Mapping[str, str]]], *, source_path: str | Path, allow_reference_ont_fastq=False
) -> ManifestSet:
    """Validate normalized in-memory JSON collections without reading table files."""
    source_path = Path(source_path).resolve()
    root_path = source_path.parent
    paths = {name: source_path for name in MANIFEST_ORDER}
    rows_by_name: dict[str, tuple[dict[str, str], ...]] = {}
    hashes: dict[str, str] = {}
    for manifest_name in MANIFEST_ORDER:
        rows = [dict(row) for row in records[manifest_name]]
        if not rows and manifest_name != "libraries.tsv":
            raise ManifestContractError(f"{manifest_name.removesuffix('.tsv')} must contain records")
        columns = set().union(*(row.keys() for row in rows)) if rows else set(REQUIRED_COLUMNS[manifest_name])
        _require_columns(manifest_name, columns, REQUIRED_COLUMNS[manifest_name])
        # JSON permits omitted optional fields. The scientific table projection
        # uses the same blank-cell semantics as the original row validators.
        rows = [{column: row.get(column, "") for column in columns} for row in rows]
        for row in rows:
            for column in REQUIRED_NONBLANK_COLUMNS[manifest_name]:
                if (manifest_name == "sequencing_inputs.tsv"
                    and sequencing_input_provenance_kind(row) == DERIVED_DATASET_PROVENANCE
                    and column in {"RUNID", "EXPERIMENTID", "LANEID", "BARCODEID", "SEQ_PLATFORM"}):
                    continue
                if (
                    manifest_name == "sequencing_inputs.tsv"
                    and sequencing_input_provenance_kind(row) in DIRECT_SAMPLE_PROVENANCE
                    and column in {"EXPERIMENTID", "LANEID", "SEQ_PLATFORM"}
                ):
                    # Native run metadata does not assert an experiment, lane,
                    # or instrument model when those values are unknown.
                    continue
                _require_nonblank(row, column, manifest_name=manifest_name)
        _require_unique(manifest_name, rows, PRIMARY_KEYS[manifest_name])
        rows_by_name[manifest_name] = tuple(
            sorted(rows, key=lambda row: _key(row, PRIMARY_KEYS[manifest_name]))
        )
        hashes[manifest_name] = None

    from daylily_omics_analysis.ont_hours import per_analysis_unit_ont_fastq_hour_window

    for row in rows_by_name["analysis_units.tsv"]:
        try:
            per_analysis_unit_ont_fastq_hour_window(
                row, analysis_unit_uid=row.get("ANALYSIS_UNIT_UID", ""),
            )
        except ValueError as exc:
            raise ManifestContractError(f"analysis_units.tsv: {exc}") from exc
        for column in ("SUBSAMPLE_PCT", "ONT_SUBSAMPLE_PCT"):
            try:
                normalize_subsample_fraction(row.get(column, ""), field_name=column)
            except ValueError as exc:
                raise ManifestContractError(
                    f"analysis_units.tsv ANALYSIS_UNIT_UID="
                    f"{row.get('ANALYSIS_UNIT_UID', '')!r}: {exc}"
                ) from exc
        trim_length = (row.get("ILMN_TRIM_READ_LENGTH", "") or "").strip()
        if trim_length not in {"", "na", "None", "0"}:
            try:
                valid_trim_length = int(trim_length) > 0
            except (TypeError, ValueError):
                valid_trim_length = False
            if not valid_trim_length:
                raise ManifestContractError(
                    f"analysis_units.tsv ANALYSIS_UNIT_UID="
                    f"{row.get('ANALYSIS_UNIT_UID', '')!r}: "
                    "ILMN_TRIM_READ_LENGTH must be a positive integer or "
                    f"blank/na/None/0; got {row.get('ILMN_TRIM_READ_LENGTH')!r}"
                )

    specimens = rows_by_name["specimens.tsv"]
    samples = rows_by_name["samples.tsv"]
    libraries = rows_by_name["libraries.tsv"]
    sequencing_inputs = rows_by_name["sequencing_inputs.tsv"]
    analysis_units = rows_by_name["analysis_units.tsv"]
    links = rows_by_name["analysis_unit_inputs.tsv"]
    for row in sequencing_inputs:
        validate_sequencing_input_provenance(row, allow_reference_ont_fastq=allow_reference_ont_fastq)
    native_inputs = tuple(
        row for row in sequencing_inputs
        if sequencing_input_provenance_kind(row) in DIRECT_SAMPLE_PROVENANCE
    )
    physical_inputs = tuple(
        row for row in sequencing_inputs
        if sequencing_input_provenance_kind(row) == PHYSICAL_LIBRARY_PROVENANCE
    )
    if not libraries and len(native_inputs) != len(sequencing_inputs):
        raise ManifestContractError(
            "header-only libraries.tsv is permitted only when every sequencing input "
            "explicitly declares direct sample provenance"
        )

    identifier_columns = (
        ("specimens.tsv", specimens, "SPECIMEN_ID"),
        ("samples.tsv", samples, "SAMPLEID"),
        ("samples.tsv", samples, "SPECIMEN_ID"),
        ("libraries.tsv", libraries, "LIBRARY_ID"),
        ("libraries.tsv", libraries, "SAMPLEID"),
        ("sequencing_inputs.tsv", sequencing_inputs, "SEQUENCING_INPUT_UID"),
        ("sequencing_inputs.tsv", physical_inputs, "LIBRARY_ID"),
        ("sequencing_inputs.tsv", native_inputs, "SAMPLEID"),
        ("analysis_units.tsv", analysis_units, "ANALYSIS_UNIT_UID"),
        ("analysis_units.tsv", analysis_units, "SAMPLEID"),
        ("analysis_unit_inputs.tsv", links, "ANALYSIS_UNIT_UID"),
        ("analysis_unit_inputs.tsv", links, "SEQUENCING_INPUT_UID"),
    )
    for manifest_name, rows, column in identifier_columns:
        for row in rows:
            _require_identifier(
                row[column], label=f"{manifest_name}:{column}",
                workflow_name=column in {"SPECIMEN_ID", "SAMPLEID"},
            )

    unique_euid_columns = (
        ("specimens.tsv", specimens, "SPECIMEN_EUID"),
        ("samples.tsv", samples, "SAMPLE_EUID"),
        ("libraries.tsv", libraries, "LIBRARY_EUID"),
        ("analysis_units.tsv", analysis_units, "ANALYSIS_UNIT_EUID"),
    )
    repeated_euid_columns = (
        ("specimens.tsv", specimens, "SUBJECT_EUID"),
        ("sequencing_inputs.tsv", sequencing_inputs, "POOL_TUBE_EUID"),
        ("sequencing_inputs.tsv", sequencing_inputs, "SEQUENCING_RUN_EUID"),
        ("sequencing_inputs.tsv", sequencing_inputs, "SOURCE_ARTIFACT_EUID"),
        ("analysis_units.tsv", analysis_units, "DELIVERY_EUID"),
    )
    for manifest_name, rows, column in (*unique_euid_columns, *repeated_euid_columns):
        nonblank = [row[column] for row in rows if row.get(column, "").lower() not in BLANK_VALUES]
        for value in nonblank:
            _require_identifier(value, label=f"{manifest_name}:{column}")
    for manifest_name, rows, column in unique_euid_columns:
        nonblank = [row[column] for row in rows if row.get(column, "").lower() not in BLANK_VALUES]
        if len(nonblank) != len(set(nonblank)):
            raise ManifestContractError(f"{manifest_name} has duplicate nonblank {column}")

    specimen_ids = {row["SPECIMEN_ID"] for row in specimens}
    sample_ids = {row["SAMPLEID"] for row in samples}
    library_ids = {row["LIBRARY_ID"] for row in libraries}
    input_ids = {row["SEQUENCING_INPUT_UID"] for row in sequencing_inputs}
    unit_ids = {row["ANALYSIS_UNIT_UID"] for row in analysis_units}

    def require_fk(
        *, manifest_name: str, rows: Sequence[Mapping[str, str]], column: str, parents: set[str]
    ) -> None:
        missing = sorted({row[column] for row in rows} - parents)
        if missing:
            raise ManifestContractError(
                f"{manifest_name} has orphan {column} value(s): {missing}"
            )

    require_fk(
        manifest_name="samples.tsv", rows=samples, column="SPECIMEN_ID", parents=specimen_ids
    )
    require_fk(
        manifest_name="libraries.tsv", rows=libraries, column="SAMPLEID", parents=sample_ids
    )
    require_fk(
        manifest_name="sequencing_inputs.tsv",
        rows=physical_inputs,
        column="LIBRARY_ID",
        parents=library_ids,
    )
    require_fk(
        manifest_name="sequencing_inputs.tsv", rows=native_inputs,
        column="SAMPLEID", parents=sample_ids,
    )
    require_fk(
        manifest_name="analysis_unit_inputs.tsv",
        rows=links,
        column="ANALYSIS_UNIT_UID",
        parents=unit_ids,
    )
    require_fk(
        manifest_name="analysis_unit_inputs.tsv",
        rows=links,
        column="SEQUENCING_INPUT_UID",
        parents=input_ids,
    )
    require_fk(
        manifest_name="analysis_units.tsv",
        rows=analysis_units,
        column="SAMPLEID",
        parents=sample_ids,
    )
    _require_unique(
        "analysis_unit_inputs.tsv", links, ("ANALYSIS_UNIT_UID", "SEQUENCING_INPUT_UID")
    )

    children_by_parent = (
        ("specimen", specimen_ids, {row["SPECIMEN_ID"] for row in samples}),
        ("sample", sample_ids, {row["SAMPLEID"] for row in (*libraries, *native_inputs)}),
        ("library", library_ids, {row["LIBRARY_ID"] for row in physical_inputs}),
        ("sequencing input", input_ids, {row["SEQUENCING_INPUT_UID"] for row in links}),
        ("analysis unit", unit_ids, {row["ANALYSIS_UNIT_UID"] for row in links}),
    )
    for label, parents, referenced in children_by_parent:
        unreferenced = sorted(parents - referenced)
        if unreferenced:
            raise ManifestContractError(
                f"{label} key(s) have no required child/link rows: {unreferenced}"
            )

    input_by_id = {row["SEQUENCING_INPUT_UID"]: row for row in sequencing_inputs}
    input_modality: dict[str, str] = {}
    for row in sequencing_inputs:
        _source_kind, modality, _layout = validate_sequencing_input_source(row)
        input_modality[row["SEQUENCING_INPUT_UID"]] = modality
    library_by_id = {row["LIBRARY_ID"]: row for row in libraries}
    sample_by_id = {row["SAMPLEID"]: row for row in samples}
    specimen_by_id = {row["SPECIMEN_ID"]: row for row in specimens}
    unit_by_id = {row["ANALYSIS_UNIT_UID"]: row for row in analysis_units}
    links_by_unit: dict[str, list[Mapping[str, str]]] = defaultdict(list)
    for link in links:
        role = link["ROLE"]
        if role not in ROLES:
            raise ManifestContractError(
                f"analysis_unit_inputs.tsv ROLE must be one of {sorted(ROLES)}; "
                f"observed {role!r}"
            )
        input_uid = link["SEQUENCING_INPUT_UID"]
        if role != input_modality[input_uid]:
            raise ManifestContractError(
                f"analysis_unit_inputs.tsv ROLE {role!r} for {input_uid!r} "
                f"must equal its declared MODALITY {input_modality[input_uid]!r}"
            )
        try:
            order = int(link["INPUT_ORDINAL"])
        except ValueError as exc:
            raise ManifestContractError(
                f"analysis_unit_inputs.tsv INPUT_ORDINAL must be a positive integer; "
                f"observed {link['INPUT_ORDINAL']!r}"
            ) from exc
        if order < 1 or str(order) != link["INPUT_ORDINAL"]:
            raise ManifestContractError(
                f"analysis_unit_inputs.tsv INPUT_ORDINAL must use canonical positive integers; "
                f"observed {link['INPUT_ORDINAL']!r}"
            )
        links_by_unit[link["ANALYSIS_UNIT_UID"]].append(link)

    for unit_id, unit_links in links_by_unit.items():
        orders = sorted(int(link["INPUT_ORDINAL"]) for link in unit_links)
        if orders != list(range(1, len(unit_links) + 1)):
            raise ManifestContractError(
                f"analysis unit {unit_id!r} INPUT_ORDINAL must be contiguous from 1; "
                f"observed {orders}"
            )
        resolved_samples = {
            sequencing_input_sample_id(input_by_id[link["SEQUENCING_INPUT_UID"]], library_by_id)
            for link in unit_links
        }
        if len(resolved_samples) != 1:
            raise ManifestContractError(
                f"analysis unit {unit_id!r} resolves to multiple SAMPLEID values: "
                f"{sorted(resolved_samples)}"
            )
        declared_sample = unit_by_id[unit_id]["SAMPLEID"]
        if any(
            sequencing_input_provenance_kind(input_by_id[link["SEQUENCING_INPUT_UID"]])
            == ULTIMA_NATIVE_PROVENANCE for link in unit_links
        ):
            try:
                normalize_subsample_fraction(
                    unit_by_id[unit_id].get("ULTIMA_SUBSAMPLE_PCT"), field_name="ULTIMA_SUBSAMPLE_PCT"
                )
            except ValueError as exc:
                raise ManifestContractError(f"analysis unit {unit_id!r}: {exc}") from exc
        resolved_sample = next(iter(resolved_samples))
        if declared_sample != resolved_sample:
            raise ManifestContractError(
                f"analysis unit {unit_id!r} declares SAMPLEID {declared_sample!r} "
                f"but selected inputs resolve to {resolved_sample!r}"
            )

        delivery_profile = unit_by_id[unit_id].get("DELIVERY_PROFILE", "")
        effective_delivery_profile = delivery_profile or "local"
        customer_delivery_id = unit_by_id[unit_id].get("CUSTOMER_DELIVERY_ID", "")
        if _nonblank_manifest_value(customer_delivery_id) and (
            not _nonblank_manifest_value(delivery_profile)
            or effective_delivery_profile == "local"
        ):
            raise ManifestContractError(
                f"analysis unit {unit_id!r} has CUSTOMER_DELIVERY_ID but "
                "DELIVERY_PROFILE does not declare customer-release intent"
            )
        if effective_delivery_profile != "local":
            if any(
                sequencing_input_provenance_kind(input_by_id[link["SEQUENCING_INPUT_UID"]])
                in DIRECT_SAMPLE_PROVENANCE for link in unit_links
            ):
                raise ManifestContractError(
                    f"analysis unit {unit_id!r} has unresolved physical-library "
                    "provenance and is not eligible for customer release"
                )
            sample = sample_by_id[declared_sample]
            specimen = specimen_by_id[sample["SPECIMEN_ID"]]
            selected_libraries = [
                library_by_id[
                    input_by_id[link["SEQUENCING_INPUT_UID"]]["LIBRARY_ID"]
                ]
                for link in unit_links
            ]
            release_euids = (
                ("SUBJECT_EUID", specimen["SUBJECT_EUID"]),
                ("SPECIMEN_EUID", specimen.get("SPECIMEN_EUID", "")),
                ("SAMPLE_EUID", sample.get("SAMPLE_EUID", "")),
                *(
                    ("LIBRARY_EUID", library.get("LIBRARY_EUID", ""))
                    for library in selected_libraries
                ),
                (
                    "ANALYSIS_UNIT_EUID",
                    unit_by_id[unit_id].get("ANALYSIS_UNIT_EUID", ""),
                ),
                ("DELIVERY_EUID", unit_by_id[unit_id].get("DELIVERY_EUID", "")),
            )
            blank_fields = [
                field
                for field, value in release_euids
                if not _nonblank_manifest_value(value)
            ]
            if blank_fields:
                raise ManifestContractError(
                    f"analysis unit {unit_id!r} customer-release profile has blank "
                    f"EUID field(s): {sorted(set(blank_fields))}"
                )
            test_fields = [
                field
                for field, value in release_euids
                if str(value).startswith(TEST_EUID_PREFIX)
            ]
            if test_fields:
                raise ManifestContractError(
                    f"analysis unit {unit_id!r} customer-release profile contains "
                    f"reserved test EUIDs in field(s): {sorted(set(test_fields))}"
                )
    return ManifestSet(root=root_path, paths=paths, rows=rows_by_name, hashes=hashes,
                       allow_reference_ont_fastq=allow_reference_ont_fastq)


def validation_receipt(manifests: ManifestSet) -> dict[str, object]:
    """Build a local evidence receipt for a validated manifest set."""

    return {
        "schema_version": "dayoa.manifests.validation.v1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "manifest_order": list(MANIFEST_ORDER),
        "inputs": {
            name: {
                "path": str(manifests.paths[name]),
                "sha256": manifests.hashes[name],
                "rows": len(manifests.rows[name]),
            }
            for name in MANIFEST_ORDER
        },
        "row_counts": {name: len(manifests.rows[name]) for name in MANIFEST_ORDER},
        "invariants": {
            "provider_neutral": True,
            "network_accessed": False,
            "identifiers_created": False,
            "identifiers_rewritten": False,
            "subject_euid_required": True,
            "other_euid_values_optional": True,
            "foreign_keys_valid": True,
            "deterministic_order_valid": True,
        },
    }


def _atomic_json(path: Path, payload: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True, allow_nan=False)
            handle.write("\n")
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


