"""Terminal result construction for supported solo-platform SegDup callers."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Mapping, Sequence

from daylily_omics_analysis.hiomr2_component_status import (
    artifact_record,
    make_component_receipt,
    write_component_receipt,
)
from daylily_omics_analysis.hiomr2_segdup_status import (
    Hiomr2SegdupStatusError,
    classify_segdup_result,
    validate_classification,
)


SOLO_SEGDUP_TOOL_VERSION = "0.9.0"
SOLO_SEGDUP_PLATFORMS = frozenset(
    ("illumina", "ultima", "complete_genomics")
)


def _yaml_has_gene(path: Path | str | None, result_gene: str) -> bool:
    if path is None:
        return False
    source = Path(path)
    if source.is_symlink() or not source.is_file() or source.stat().st_size <= 0:
        return False
    text = source.read_text(encoding="utf-8", errors="replace")
    return re.search(rf"(?m)^\s*{re.escape(result_gene)}\s*:", text) is not None


def classify_solo_segdup_result(
    *,
    gene: str,
    result_gene: str,
    source_return_code: int,
    caller_log: Path | str,
    expected_sample: str,
    expects_vcf: bool,
    evidence_yaml: Path | str | None = None,
    vcf_path: Path | str | None = None,
    tbi_path: Path | str | None = None,
) -> dict[str, object]:
    """Classify a solo attempt and require gene-specific YAML evidence.

    Caller and scientific output defects are terminal component outcomes.  This
    function assumes that configuration, reference, input identity, and engine
    validation already succeeded before the caller was attempted.
    """

    classification = classify_segdup_result(
        gene=gene,
        source_return_code=source_return_code,
        caller_log=caller_log,
        expected_sample=expected_sample,
        expects_vcf=expects_vcf,
        evidence_yaml=evidence_yaml,
        vcf_path=vcf_path,
        tbi_path=tbi_path,
    )
    if classification["outcome"] == "zero_copy":
        return classification

    yaml_valid = _yaml_has_gene(evidence_yaml, result_gene)
    roles = list(classification["authorized_artifact_roles"])
    if "caller_evidence" in roles and not yaml_valid:
        roles.remove("caller_evidence")
        classification["authorized_artifact_roles"] = roles

    if source_return_code == 0 and classification["status"] == "PASS" and not yaml_valid:
        classification.update(
            status="FAIL",
            outcome="output_validation_failed",
            reason_code="EXPECTED_GENE_EVIDENCE_MISSING_OR_INVALID",
            reason_message=(
                "caller exited zero but the gene-specific YAML evidence is absent "
                "or malformed"
            ),
            completion_kind="caller_exit_and_output_validation",
            completion_evidence=["exit=0"],
            authorized_artifact_roles=["caller_log"],
        )
    return validate_classification(classification)


def make_solo_segdup_receipt(
    *,
    classification: Mapping[str, object],
    analysis_unit_uid: str,
    sample_id: str,
    sequencing_platform: str,
    source_return_code: int,
    command: Sequence[str],
    artifact_paths: Mapping[str, Path | str],
    artifact_destinations: Mapping[str, Path | str],
    output_path: Path | str,
    routing_display: str,
) -> Path:
    """Write one receipt-last solo SegDup component result."""

    classified = validate_classification(dict(classification))
    platform = str(sequencing_platform or "").strip()
    if platform not in SOLO_SEGDUP_PLATFORMS:
        raise Hiomr2SegdupStatusError(
            f"unsupported solo SegDup sequencing platform: {platform!r}"
        )
    roles = list(classified["authorized_artifact_roles"])
    if set(artifact_paths) != set(roles) or set(artifact_destinations) != set(roles):
        raise Hiomr2SegdupStatusError(
            "solo SegDup receipt artifact maps must exactly match authorized roles"
        )
    artifacts = [
        artifact_record(
            role,
            artifact_paths[role],
            recorded_path=artifact_destinations[role],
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
        tool_version=SOLO_SEGDUP_TOOL_VERSION,
        source_return_code=source_return_code,
        reason_code=str(classified["reason_code"]),
        reason_message=str(classified["reason_message"]),
        command=list(command),
        completion_kind=str(classified["completion_kind"]),
        completion_evidence=list(classified["completion_evidence"]),
        artifacts=artifacts,
        metadata={
            "analysis_mode": "solo",
            "sequencing_platform": platform,
            "gene": classified["gene"],
            "routing_display": routing_display,
        },
        validate_artifacts=False,
    )
    return write_component_receipt(output_path, payload, validate_artifacts=False)
