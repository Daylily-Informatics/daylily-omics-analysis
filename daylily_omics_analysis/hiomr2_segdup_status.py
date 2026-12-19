"""Classify SegDup terminal outcomes without fabricating scientific artifacts."""

from __future__ import annotations

import gzip
import json
import os
import re
import uuid
from pathlib import Path
from typing import Mapping, Sequence

from daylily_omics_analysis.hiomr2_component_status import (
    artifact_record,
    make_component_receipt,
    write_component_receipt,
)


CLASSIFICATION_SCHEMA = "dayoa.hiomr2_segdup_classification/1.0"
ZERO_COPY_MESSAGE = "No regions with copy number > 0, skipping variant calling"
HBA_COMPLETION_MESSAGE = "Completed HBA"
NO_CALL_PATTERNS = (
    re.compile(r"\bno[ _-]?call\b", re.IGNORECASE),
    re.compile(r"unable to resolve (?:a )?genotype", re.IGNORECASE),
    re.compile(r"no interpretable genotype", re.IGNORECASE),
)


class Hiomr2SegdupStatusError(RuntimeError):
    """Raised when SegDup evidence cannot support a trustworthy receipt."""


def classify_sr_preparation(*, source_return_code: int, command_log: Path | str) -> str:
    """Terminalize recognized input failures, never infrastructure/unknown errors.

    Successful samtools exit codes are the preparation authority. This does
    not reopen, hash or otherwise revalidate the full BAM. On failure, only
    explicit malformed/unsorted-input diagnostics authorize an upstream FAIL
    receipt; everything else remains a hard rule failure eligible for retry.
    """
    if source_return_code == 0:
        return "PASS"
    _, diagnostic = _read_text(command_log, "SR preparation command log")
    infrastructure = re.compile(
        r"no space left|disk quota exceeded|input/output error|stale file handle|"
        r"permission denied|read-only file system|cannot allocate memory|"
        r"out of memory|too many open files|no such file or directory|"
        r"failed to write|error writing|failed to close|connection timed out",
        re.IGNORECASE,
    )
    invalid_input = re.compile(
        r"truncated file|truncated block|crc32 checksum mismatch|"
        r"unsorted positions|chromosome blocks not continuous|"
        r"no SQ lines present|NO_COOR reads not in a single block",
        re.IGNORECASE,
    )
    if (
        source_return_code < 0
        or source_return_code >= 126
        or infrastructure.search(diagnostic)
        or not invalid_input.search(diagnostic)
    ):
        raise Hiomr2SegdupStatusError(
            "SR preparation infrastructure or unclassified failure "
            f"(exit={source_return_code}); see {command_log}. "
            "No preparation status or downstream-failure receipt is authorized."
        )
    return "FAIL"


def _nonempty(path: Path | str, label: str) -> Path:
    source = Path(path)
    if source.is_symlink() or not source.is_file() or source.stat().st_size <= 0:
        raise Hiomr2SegdupStatusError(
            f"{label} must be a non-empty materialized regular file: {source}"
        )
    return source.resolve()


def _read_text(path: Path | str, label: str) -> tuple[Path, str]:
    source = _nonempty(path, label)
    try:
        return source, source.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise Hiomr2SegdupStatusError(f"cannot read {label} {source}: {exc}") from exc


def _vcf_sample(vcf: Path) -> str:
    try:
        with gzip.open(vcf, "rt", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("#CHROM\t"):
                    columns = line.rstrip("\n").split("\t")
                    if len(columns) != 10:
                        raise Hiomr2SegdupStatusError(
                            f"SegDup VCF must contain exactly one sample: {vcf}"
                        )
                    return columns[9]
                if not line.startswith("#"):
                    break
    except (OSError, EOFError, UnicodeError) as exc:
        raise Hiomr2SegdupStatusError(
            f"SegDup VCF is not readable gzip VCF data: {vcf}: {exc}"
        ) from exc
    raise Hiomr2SegdupStatusError(f"SegDup VCF has no #CHROM header: {vcf}")


def _validate_vcf_pair(
    vcf_path: Path | str,
    tbi_path: Path | str,
    *,
    expected_sample: str,
) -> tuple[Path, Path]:
    vcf = _nonempty(vcf_path, "SegDup VCF")
    tbi = _nonempty(tbi_path, "SegDup VCF index")
    if _vcf_sample(vcf) != expected_sample:
        raise Hiomr2SegdupStatusError(
            "SegDup VCF sample mismatch: "
            f"expected={expected_sample!r}, observed={_vcf_sample(vcf)!r}, path={vcf}"
        )
    try:
        with gzip.open(tbi, "rb") as handle:
            if handle.read(4) != b"TBI\x01":
                raise Hiomr2SegdupStatusError(
                    f"SegDup index does not contain TBI magic: {tbi}"
                )
    except (OSError, EOFError) as exc:
        raise Hiomr2SegdupStatusError(
            f"SegDup index is not readable BGZF/TBI data: {tbi}: {exc}"
        ) from exc
    return vcf, tbi


def classify_segdup_result(
    *,
    gene: str,
    source_return_code: int,
    caller_log: Path | str,
    expected_sample: str,
    expects_vcf: bool,
    evidence_yaml: Path | str | None = None,
    vcf_path: Path | str | None = None,
    tbi_path: Path | str | None = None,
) -> dict[str, object]:
    """Classify a fresh SegDup attempt from explicit completion evidence."""

    log_path, log_text = _read_text(caller_log, "SegDup caller log")
    gene_token = str(gene or "").strip()
    if not gene_token:
        raise Hiomr2SegdupStatusError("gene must be non-empty")
    if not isinstance(source_return_code, int) or isinstance(source_return_code, bool):
        raise Hiomr2SegdupStatusError("source_return_code must be an integer")

    available_roles = ["caller_log"]
    if evidence_yaml is not None and Path(evidence_yaml).is_file() and Path(evidence_yaml).stat().st_size:
        _nonempty(evidence_yaml, "SegDup evidence YAML")
        available_roles.append("caller_evidence")

    if source_return_code != 0:
        return {
            "schema": CLASSIFICATION_SCHEMA,
            "gene": gene_token,
            "status": "FAIL",
            "outcome": "caller_failed",
            "reason_code": "CALLER_NONZERO_EXIT",
            "reason_message": f"SegDup caller exited with return code {source_return_code}",
            "completion_kind": "caller_exit",
            "completion_evidence": [f"exit={source_return_code}"],
            "authorized_artifact_roles": available_roles,
        }

    zero_copy = (
        gene_token == "HBA"
        and ZERO_COPY_MESSAGE in log_text
        and HBA_COMPLETION_MESSAGE in log_text
    )
    if zero_copy:
        if (vcf_path is not None and Path(vcf_path).exists()) or (
            tbi_path is not None and Path(tbi_path).exists()
        ):
            raise Hiomr2SegdupStatusError(
                "HBA zero-copy evidence is inconsistent with a VCF/index output"
            )
        return {
            "schema": CLASSIFICATION_SCHEMA,
            "gene": gene_token,
            "status": "PASS",
            "outcome": "zero_copy",
            "reason_code": "ZERO_COPY",
            "reason_message": "caller completed after determining zero modeled HBA copies",
            "completion_kind": "caller_exit_and_zero_copy_evidence",
            "completion_evidence": [
                "exit=0",
                ZERO_COPY_MESSAGE,
                HBA_COMPLETION_MESSAGE,
            ],
            "authorized_artifact_roles": available_roles,
        }

    if not expects_vcf:
        if evidence_yaml is None or not Path(evidence_yaml).is_file():
            return {
                "schema": CLASSIFICATION_SCHEMA,
                "gene": gene_token,
                "status": "FAIL",
                "outcome": "output_validation_failed",
                "reason_code": "EXPECTED_EVIDENCE_MISSING",
                "reason_message": "caller exited zero but required gene evidence is absent",
                "completion_kind": "caller_exit_and_output_validation",
                "completion_evidence": ["exit=0"],
                "authorized_artifact_roles": ["caller_log"],
            }
        return {
            "schema": CLASSIFICATION_SCHEMA,
            "gene": gene_token,
            "status": "PASS",
            "outcome": "called_no_small_variant_contract",
            "reason_code": "CALLED",
            "reason_message": "caller completed the configured non-VCF gene contract",
            "completion_kind": "caller_exit_and_output_validation",
            "completion_evidence": ["exit=0", "caller_evidence_validated"],
            "authorized_artifact_roles": available_roles,
        }

    if vcf_path is not None and tbi_path is not None:
        try:
            _validate_vcf_pair(vcf_path, tbi_path, expected_sample=expected_sample)
        except Hiomr2SegdupStatusError:
            pass
        else:
            return {
                "schema": CLASSIFICATION_SCHEMA,
                "gene": gene_token,
                "status": "PASS",
                "outcome": "called",
                "reason_code": "CALLED",
                "reason_message": "caller completed with a validated sample-matched VCF/index",
                "completion_kind": "caller_exit_and_output_validation",
                "completion_evidence": [
                    "exit=0",
                    "vcf_header_validated",
                    "vcf_sample_identity_validated",
                    "tbi_magic_validated",
                ],
                "authorized_artifact_roles": available_roles
                + ["result_vcf", "result_vcf_index"],
            }

    no_call_match = next(
        (pattern.search(log_text) for pattern in NO_CALL_PATTERNS if pattern.search(log_text)),
        None,
    )
    if no_call_match is not None:
        return {
            "schema": CLASSIFICATION_SCHEMA,
            "gene": gene_token,
            "status": "NO_CALL",
            "outcome": "unresolved",
            "reason_code": "UNRESOLVED_GENOTYPE",
            "reason_message": "caller completed without an interpretable genotype",
            "completion_kind": "caller_exit_and_no_call_evidence",
            "completion_evidence": ["exit=0", no_call_match.group(0)],
            "authorized_artifact_roles": available_roles,
        }

    return {
        "schema": CLASSIFICATION_SCHEMA,
        "gene": gene_token,
        "status": "FAIL",
        "outcome": "output_validation_failed",
        "reason_code": "EXPECTED_VARIANT_OUTPUT_MISSING_OR_INVALID",
        "reason_message": "caller exited zero but no valid VCF/index or explicit no-call evidence exists",
        "completion_kind": "caller_exit_and_output_validation",
        "completion_evidence": ["exit=0"],
        "authorized_artifact_roles": available_roles,
    }


def validate_classification(raw: object) -> dict[str, object]:
    if not isinstance(raw, dict) or raw.get("schema") != CLASSIFICATION_SCHEMA:
        raise Hiomr2SegdupStatusError(
            f"classification must use schema={CLASSIFICATION_SCHEMA!r}"
        )
    required = {
        "schema",
        "gene",
        "status",
        "outcome",
        "reason_code",
        "reason_message",
        "completion_kind",
        "completion_evidence",
        "authorized_artifact_roles",
    }
    if set(raw) != required:
        raise Hiomr2SegdupStatusError(
            f"classification keys differ from schema: {sorted(set(raw) ^ required)}"
        )
    if raw["status"] not in {"PASS", "NO_CALL", "FAIL"}:
        raise Hiomr2SegdupStatusError("classification status is invalid")
    roles = raw["authorized_artifact_roles"]
    if not isinstance(roles, list) or len(roles) != len(set(roles)):
        raise Hiomr2SegdupStatusError(
            "authorized_artifact_roles must be a unique list"
        )
    if raw["outcome"] == "zero_copy" and any(
        role in {"result_vcf", "result_vcf_index"} for role in roles
    ):
        raise Hiomr2SegdupStatusError("zero-copy classification cannot authorize VCFs")
    return dict(raw)


def write_classification(path: Path | str, payload: Mapping[str, object]) -> Path:
    validated = validate_classification(dict(payload))
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(f".{output.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(validated, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    return output


def load_classification(path: Path | str) -> dict[str, object]:
    source = _nonempty(path, "SegDup classification")
    try:
        return validate_classification(json.loads(source.read_text(encoding="utf-8")))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise Hiomr2SegdupStatusError(
            f"cannot parse SegDup classification {source}: {exc}"
        ) from exc


def make_segdup_receipt(
    *,
    classification: Mapping[str, object],
    analysis_unit_uid: str,
    sample_id: str,
    source_return_code: int,
    command: Sequence[str],
    tool_version: str,
    artifact_paths: Mapping[str, Path | str],
    artifact_destinations: Mapping[str, Path | str] | None = None,
    output_path: Path | str,
    routing_display: str,
) -> Path:
    classified = validate_classification(dict(classification))
    roles = list(classified["authorized_artifact_roles"])
    missing = sorted(set(roles) - set(artifact_paths))
    unexpected = sorted(set(artifact_paths) - set(roles))
    if missing or unexpected:
        raise Hiomr2SegdupStatusError(
            f"receipt artifact map mismatch: missing={missing}, unexpected={unexpected}"
        )
    destinations = dict(artifact_destinations or {})
    if destinations and set(destinations) != set(roles):
        raise Hiomr2SegdupStatusError(
            "receipt artifact destination map mismatch: "
            f"missing={sorted(set(roles) - set(destinations))}, "
            f"unexpected={sorted(set(destinations) - set(roles))}"
        )
    artifacts = [
        artifact_record(
            role,
            artifact_paths[role],
            recorded_path=destinations.get(role),
        )
        for role in roles
    ]
    payload = make_component_receipt(
        analysis_unit_uid=analysis_unit_uid,
        sample_id=sample_id,
        component_id=f"segdup:{classified['gene']}",
        status=str(classified["status"]),
        outcome=str(classified["outcome"]),
        execution_attempted=True,
        tool_name="segdup-caller",
        tool_version=tool_version,
        source_return_code=source_return_code,
        reason_code=str(classified["reason_code"]),
        reason_message=str(classified["reason_message"]),
        command=list(command),
        completion_kind=str(classified["completion_kind"]),
        completion_evidence=list(classified["completion_evidence"]),
        artifacts=artifacts,
        metadata={"gene": classified["gene"], "routing_display": routing_display},
        validate_artifacts=not bool(destinations),
    )
    return write_component_receipt(
        output_path,
        payload,
        validate_artifacts=not bool(destinations),
    )
