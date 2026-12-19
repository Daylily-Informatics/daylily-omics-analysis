"""Aggregate per-ROI RTG results into one configured per-AU component."""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

from daylily_omics_analysis.hiomr2_component_status import (
    artifact_record,
    load_component_receipt,
    make_component_receipt,
    write_component_receipt,
)


DEFAULT_FIELDS = [
    "Sample", "SampleID", "AnalysisUnitUID", "ConcordanceStatus",
    "VariantClass", "InputSample", "TgtRegionSize", "TN", "FN", "TP", "FP",
    "Fscore", "Sensitivity-Recall", "Specificity", "FDR", "PPV", "Precision",
    "AltId", "ROI", "AllVarMeanDP", "CovBin", "Aligner", "Deduper", "SNVCaller",
]


class Hiomr2RtgComponentResultError(RuntimeError):
    """Raised when RTG ROI results are incomplete or inconsistent."""


def _read(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        if not reader.fieldnames:
            raise Hiomr2RtgComponentResultError(f"RTG MQC has no header: {path}")
        return list(reader.fieldnames), [dict(row) for row in reader]


def aggregate(
    *,
    result_roots: list[Path],
    output_receipt: Path,
    output_mqc: Path,
    analysis_unit_uid: str,
    sample_id: str,
    callset: str,
) -> dict[str, object]:
    if not result_roots:
        raise Hiomr2RtgComponentResultError("configured RTG requires at least one ROI")
    fields: list[str] | None = None
    rows: list[dict[str, str]] = []
    failed: list[dict[str, object]] = []
    roi_receipts: list[str] = []
    roi_execution_attempted = False
    for root_value in result_roots:
        root = root_value.resolve()
        receipt_path = root / "component-status.json"
        receipt = load_component_receipt(
            receipt_path,
            validate_artifacts=True,
            expected_analysis_unit_uid=analysis_unit_uid,
            expected_sample_id=sample_id,
        )
        component_id = str(receipt["component_id"])
        if not component_id.startswith("rtg_vcfeval:"):
            raise Hiomr2RtgComponentResultError(
                f"unexpected per-ROI RTG component ID: {component_id!r}"
            )
        roi = component_id.partition(":")[2]
        metadata = receipt.get("metadata", {})
        assessment = metadata.get("assessment") or (metadata if "assessment_id" in metadata else None)
        if assessment:
            roi = assessment["roi"]
        roi_receipts.append(str(receipt_path))
        roi_execution_attempted = roi_execution_attempted or bool(
            receipt["execution_attempted"]
        )
        if receipt["status"] == "PASS":
            artifacts = {
                str(artifact["role"]): Path(str(artifact["path"]))
                for artifact in receipt["artifacts"]
            }
            if "multiqc_table" not in artifacts:
                raise Hiomr2RtgComponentResultError(
                    f"PASS RTG ROI {roi!r} lacks multiqc_table artifact"
                )
            input_fields, input_rows = _read(artifacts["multiqc_table"])
            if fields is None:
                fields = input_fields
            elif fields != input_fields:
                raise Hiomr2RtgComponentResultError("RTG ROI MQC headers differ")
            for row in input_rows:
                row["ConcordanceStatus"] = "CONFIGURED"
                rows.append(row)
        else:
            failed.append(receipt)
            failure = {field: "" for field in (fields or DEFAULT_FIELDS)}
            failure.update(
                {
                    "Sample": f"{analysis_unit_uid}.rtg.{roi}.failed",
                    "SampleID": sample_id,
                    "AnalysisUnitUID": analysis_unit_uid,
                    "ConcordanceStatus": "FAIL",
                    "ROI": roi,
                    "SNVCaller": f"sentdhiomr2_{callset}",
                }
            )
            if assessment:
                from .concordance_regions import report_dimensions
                failure.update(report_dimensions(assessment))
                failure["Sample"] = assessment["assessment_id"] + ".failed"
            rows.append(failure)
    output_fields = list(dict.fromkeys(list(fields or DEFAULT_FIELDS) + [k for row in rows for k in row]))
    if "ConcordanceStatus" not in output_fields:
        insertion = (
            output_fields.index("AnalysisUnitUID") + 1
            if "AnalysisUnitUID" in output_fields
            else len(output_fields)
        )
        output_fields.insert(insertion, "ConcordanceStatus")
    normalized_rows = [{field: row.get(field, "") for field in output_fields} for row in rows]
    output_mqc.parent.mkdir(parents=True, exist_ok=True)
    with output_mqc.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=output_fields, delimiter="\t")
        writer.writeheader()
        writer.writerows(normalized_rows)
    status = "FAIL" if failed else "PASS"
    payload = make_component_receipt(
        analysis_unit_uid=analysis_unit_uid,
        sample_id=sample_id,
        component_id="rtg_vcfeval",
        status=status,
        outcome="roi_failure" if failed else "called",
        execution_attempted=True,
        tool_name="dayoa-rtg-roi-aggregate",
        tool_version="1.0",
        source_return_code=0,
        reason_code="ROI_BENCHMARK_FAILED" if failed else "CALLED",
        reason_message=(
            f"{len(failed)} configured RTG ROI benchmark(s) failed"
            if failed
            else "Every configured RTG ROI benchmark completed"
        ),
        command=("dayoa-rtg-roi-aggregate", "--callset", callset),
        completion_kind="roi_component_receipt_aggregation",
        completion_evidence=(f"roi_receipt_count={len(result_roots)}",),
        artifacts=(artifact_record("multiqc_table", output_mqc),),
        metadata={
            "callset": callset,
            "roi_receipts": roi_receipts,
            "roi_execution_attempted": roi_execution_attempted,
        },
    )
    write_component_receipt(output_receipt, payload)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--result-root", action="append", required=True, type=Path)
    parser.add_argument("--output-receipt", required=True, type=Path)
    parser.add_argument("--output-mqc", required=True, type=Path)
    parser.add_argument("--analysis-unit-uid", required=True)
    parser.add_argument("--sample-id", required=True)
    parser.add_argument("--callset", required=True, choices=("hard_vcf", "gvcf"))
    args = parser.parse_args(argv)
    aggregate(
        result_roots=args.result_root,
        output_receipt=args.output_receipt,
        output_mqc=args.output_mqc,
        analysis_unit_uid=args.analysis_unit_uid,
        sample_id=args.sample_id,
        callset=args.callset,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
