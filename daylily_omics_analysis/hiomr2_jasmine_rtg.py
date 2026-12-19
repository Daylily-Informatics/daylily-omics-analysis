"""Diagnostic RTG vcfeval for sequence-resolved HIOMR2 Jasmine calls <=50 bp."""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, Sequence


RECEIPT_SCHEMA = "dayoa.hiomr2_jasmine_le50_rtg_receipt/1.0"
AGGREGATE_SCHEMA = "dayoa.hiomr2_jasmine_le50_rtg_aggregate/1.0"
NOT_APPLICABLE_SCHEMA = "dayoa.hiomr2_jasmine_le50_rtg_not_applicable/1.0"


class Hiomr2JasmineRtgError(RuntimeError):
    """Raised when a terminal RTG diagnostic receipt cannot be published."""


def _required_file(path: Path, label: str) -> Path:
    if path.is_symlink() or not path.is_file() or path.stat().st_size <= 0:
        raise ValueError(f"missing, empty, or non-materialized {label}: {path}")
    return path.resolve()


def _required_executable(name: str) -> str:
    value = shutil.which(name)
    if not value:
        raise ValueError(f"required executable is unavailable: {name}")
    return value




def _json_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _vcf_record_count(path: Path) -> int:
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as handle:
        return sum(1 for line in handle if line and not line.startswith("#"))


def _summary_metrics(path: Path) -> dict[str, float]:
    for raw in path.read_text(encoding="utf-8").splitlines():
        fields = raw.strip().split()
        if len(fields) < 8 or fields[0].casefold() != "none":
            continue
        return {
            "TP-base": float(fields[1]),
            "TP-call": float(fields[2]),
            "FP": float(fields[3]),
            "FN": float(fields[4]),
            "precision": float(fields[5]),
            "recall": float(fields[6]),
            "f1": float(fields[7]),
        }
    raise ValueError(f"RTG summary lacks the unfiltered None row: {path}")


def run_roi(args: argparse.Namespace) -> dict[str, Any]:
    output_root = Path(args.output_root).resolve()
    if output_root.exists():
        if (
            output_root.is_symlink()
            or not output_root.is_dir()
            or any(output_root.iterdir())
        ):
            raise Hiomr2JasmineRtgError(
                f"refusing to replace nonempty or unsafe RTG root: {output_root}"
            )
        output_root.rmdir()
    staging = output_root.parent / f".{output_root.name}.{uuid.uuid4().hex}.staging"
    staging.mkdir(parents=True)
    attempted_command: list[str] = []
    exit_code: int | None = None
    scratch_work: Path | None = None
    try:
        query = _required_file(Path(args.query_vcf), "Jasmine <=50 query VCF")
        query_tbi = _required_file(Path(args.query_tbi), "Jasmine <=50 query index")
        truth = _required_file(Path(args.truth_vcf), "RTG truth VCF")
        truth_tbi = _required_file(Path(args.truth_tbi), "RTG truth index")
        bed = _required_file(Path(args.truth_bed), "RTG truth BED")
        sdf = Path(args.sdf).resolve()
        if sdf.is_symlink() or not sdf.is_dir():
            raise ValueError(f"RTG SDF must be a materialized directory: {sdf}")
        scratch_root = Path(args.scratch_root).resolve()
        if scratch_root.is_symlink() or not scratch_root.is_dir():
            raise ValueError(
                f"RTG scratch root must be a materialized directory: {scratch_root}"
            )
        scratch_work = scratch_root / (
            f"dayoa-hiomr2-jasmine-rtg-{args.roi}-{uuid.uuid4().hex}"
        )
        scratch_work.mkdir(mode=0o700)
        result_root = scratch_work / "vcfeval"
        attempted_command = [
            _required_executable("rtg"),
            "vcfeval",
            "--decompose",
            "--squash-ploidy",
            "--ref-overlap",
            "-e",
            str(bed),
            "-b",
            str(truth),
            "-c",
            str(query),
            "-o",
            str(result_root),
            "-t",
            str(sdf),
            "--threads",
            str(args.threads),
        ]
        command_environment = dict(os.environ)
        command_environment.update(
            {
                "RTG_MEM": f"{args.memory_gb}G",
                "TMPDIR": str(scratch_work),
                "TMP": str(scratch_work),
                "TEMP": str(scratch_work),
            }
        )
        completed = subprocess.run(
            attempted_command,
            text=True,
            capture_output=True,
            check=False,
            env=command_environment,
        )
        exit_code = completed.returncode
        (staging / "rtg.log").write_text(
            "command="
            + json.dumps(attempted_command)
            + "\n"
            + f"return_code={completed.returncode}\nstdout:\n{completed.stdout}\nstderr:\n{completed.stderr}\n",
            encoding="utf-8",
        )
        if completed.returncode != 0:
            raise ValueError(f"rtg vcfeval exited with RC {completed.returncode}")
        summary = _required_file(result_root / "summary.txt", "RTG summary")
        metrics = _summary_metrics(summary)
        shutil.copytree(result_root, staging / "vcfeval", symlinks=False)
        receipt: dict[str, Any] = {
            "schema": RECEIPT_SCHEMA,
            "status": "SUCCESS",
            "roi": args.roi,
            "query_name": "jasmine_le50_sequence_resolved",
            "query_sample": args.query_sample,
            "truth_sample": args.truth_sample,
            "attempted_command": attempted_command,
            "exit_code": completed.returncode,
            "query_vcf": str(query),
            "query_vcf_sha256": None,
            "query_tbi_sha256": None,
            "query_record_count": _vcf_record_count(query),
            "truth_vcf": str(truth),
            "truth_vcf_sha256": None,
            "truth_tbi_sha256": None,
            "truth_bed": str(bed),
            "truth_bed_sha256": None,
            "metrics": metrics,
            "result_paths": {
                "summary": "vcfeval/summary.txt",
                "tp": "vcfeval/tp.vcf.gz",
                "fp": "vcfeval/fp.vcf.gz",
                "fn": "vcfeval/fn.vcf.gz",
            },
        }
    except Exception as exc:
        if not (staging / "rtg.log").exists():
            (staging / "rtg.log").write_text(
                f"diagnostic failure: {exc}\n", encoding="utf-8"
            )
        receipt = {
            "schema": RECEIPT_SCHEMA,
            "status": "DIAGNOSTIC_FAILED",
            "roi": args.roi,
            "query_name": "jasmine_le50_sequence_resolved",
            "query_sample": args.query_sample,
            "truth_sample": args.truth_sample,
            "attempted_command": attempted_command,
            "exit_code": exit_code,
            "error": str(exc),
            "query_vcf": str(args.query_vcf),
            "truth_vcf": str(args.truth_vcf),
            "truth_bed": str(args.truth_bed),
            "metrics": {},
        }
        _json_write(staging / "diagnostic_failure.json", receipt)
    finally:
        if scratch_work is not None:
            shutil.rmtree(scratch_work, ignore_errors=True)
    if getattr(args, "assessment_json", None):
        receipt["assessment"] = json.loads(args.assessment_json)
        receipt["roi"] = receipt["assessment"]["roi"]
    _json_write(staging / "terminal_receipt.json", receipt)
    os.replace(staging, output_root)
    return receipt


def aggregate(args: argparse.Namespace) -> dict[str, Any]:
    output_root = Path(args.output_root).resolve()
    if output_root.exists():
        if (
            output_root.is_symlink()
            or not output_root.is_dir()
            or any(output_root.iterdir())
        ):
            raise Hiomr2JasmineRtgError(
                f"refusing to replace nonempty or unsafe RTG aggregate root: {output_root}"
            )
        output_root.rmdir()
    staging = output_root.parent / f".{output_root.name}.{uuid.uuid4().hex}.staging"
    staging.mkdir(parents=True)
    try:
        rows = []
        seen = set()
        for raw in args.receipt:
            path = _required_file(Path(raw), "RTG terminal receipt")
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("schema") != RECEIPT_SCHEMA:
                raise Hiomr2JasmineRtgError(f"unexpected RTG receipt schema: {path}")
            roi = str(payload.get("roi") or "")
            selector = payload.get("assessment", {}).get("assessment_id", roi)
            if not roi or selector in seen:
                raise Hiomr2JasmineRtgError(f"invalid or duplicate RTG ROI: {roi!r}")
            seen.add(selector)
            if payload.get("status") not in {"SUCCESS", "DIAGNOSTIC_FAILED"}:
                raise Hiomr2JasmineRtgError(f"nonterminal RTG status: {path}")
            metrics = (
                payload.get("metrics")
                if isinstance(payload.get("metrics"), dict)
                else {}
            )
            rows.append(
                {
                    "Sample": f"{payload.get('query_sample')}.jasmine_le50.{roi}.rtg",
                    "SampleID": "HG002",
                    "AnalysisUnitUID": payload.get("query_sample"),
                    "entity_scope": "analysis_unit_roi_query",
                    "declared_grain": "analysis_unit_jasmine_le50_roi",
                    "tool": "RTG vcfeval",
                    "tool_code": "rtg",
                    "query": "jasmine_le50_sequence_resolved",
                    "ROI": roi,
                    "status": payload["status"],
                    "TP-base": metrics.get("TP-base", "."),
                    "TP-call": metrics.get("TP-call", "."),
                    "FP": metrics.get("FP", "."),
                    "FN": metrics.get("FN", "."),
                    "Precision": metrics.get("precision", "."),
                    "Sensitivity-Recall": metrics.get("recall", "."),
                    "Fscore": metrics.get("f1", "."),
                    "query_records": payload.get("query_record_count", "."),
                }
            )
            if payload.get("assessment"):
                from .concordance_regions import report_dimensions
                rows[-1].update(report_dimensions(payload["assessment"]))
                rows[-1]["Sample"] = payload["assessment"]["assessment_id"]
                rows[-1]["AnalysisUnitUID"] = payload["assessment"]["analysis_unit"]
        if not rows:
            raise Hiomr2JasmineRtgError("at least one RTG receipt is required")
        rows.sort(key=lambda row: str(row["ROI"]))
        matrix = staging / "hiomr2_jasmine_le50_rtg_mqc.tsv"
        with matrix.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(
                handle, fieldnames=tuple(rows[0]), delimiter="\t", lineterminator="\n"
            )
            writer.writeheader()
            writer.writerows(rows)
        payload = {
            "schema": AGGREGATE_SCHEMA,
            "status": "SUCCESS",
            "all_rois_terminal": True,
            "roi_count": len(rows),
            "successful_roi_count": sum(row["status"] == "SUCCESS" for row in rows),
            "diagnostic_failed_roi_count": sum(
                row["status"] == "DIAGNOSTIC_FAILED" for row in rows
            ),
            "rows": rows,
        }
        _json_write(staging / "aggregate.json", payload)
        _json_write(staging / "complete.json", payload)
        os.replace(staging, output_root)
        return payload
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _not_applicable_analysis_units(values: Sequence[str]) -> list[dict[str, str]]:
    units: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in values:
        analysis_unit_uid, separator, sample_id = raw.partition("=")
        analysis_unit_uid = analysis_unit_uid.strip()
        sample_id = sample_id.strip()
        if separator != "=" or not analysis_unit_uid or not sample_id:
            raise Hiomr2JasmineRtgError(
                "--analysis-unit must be ANALYSIS_UNIT_UID=SAMPLE_ID"
            )
        if analysis_unit_uid in seen:
            raise Hiomr2JasmineRtgError(
                f"duplicate not-applicable analysis unit: {analysis_unit_uid}"
            )
        if sample_id == "HG002":
            raise Hiomr2JasmineRtgError(
                "not-applicable RTG receipt cannot include an HG002 sample"
            )
        seen.add(analysis_unit_uid)
        units.append(
            {
                "analysis_unit_uid": analysis_unit_uid,
                "sample_id": sample_id,
            }
        )
    if not units:
        raise Hiomr2JasmineRtgError(
            "not-applicable RTG receipt requires active analysis units"
        )
    return units


def write_not_applicable(args: argparse.Namespace) -> dict[str, Any]:
    """Publish an explicit warning when the HG002-only RTG lane cannot apply."""

    reason = str(args.reason or "").strip()
    if not reason:
        raise Hiomr2JasmineRtgError("not-applicable RTG receipt requires --reason")
    units = _not_applicable_analysis_units(args.analysis_unit)
    output_root = Path(args.output_root).resolve()
    if output_root.exists():
        if (
            output_root.is_symlink()
            or not output_root.is_dir()
            or any(output_root.iterdir())
        ):
            raise Hiomr2JasmineRtgError(
                "refusing to replace nonempty or unsafe not-applicable RTG root: "
                f"{output_root}"
            )
        output_root.rmdir()
    staging = output_root.parent / f".{output_root.name}.{uuid.uuid4().hex}.staging"
    staging.mkdir(parents=True)
    try:
        rows = [
            {
                "Sample": (
                    f"{unit['analysis_unit_uid']}.jasmine_le50.not_applicable.rtg"
                ),
                "SampleID": unit["sample_id"],
                "AnalysisUnitUID": unit["analysis_unit_uid"],
                "entity_scope": "analysis_unit",
                "declared_grain": "analysis_unit_jasmine_le50_roi",
                "tool": "RTG vcfeval",
                "tool_code": "rtg",
                "query": "jasmine_le50_sequence_resolved",
                "ROI": "NOT_APPLICABLE",
                "status": "WARNING",
                "TP-base": ".",
                "TP-call": ".",
                "FP": ".",
                "FN": ".",
                "Precision": ".",
                "Sensitivity-Recall": ".",
                "Fscore": ".",
                "query_records": ".",
            }
            for unit in units
        ]
        matrix = staging / "hiomr2_jasmine_le50_rtg_mqc.tsv"
        with matrix.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=tuple(rows[0]),
                delimiter="\t",
                lineterminator="\n",
            )
            writer.writeheader()
            writer.writerows(rows)
        payload: dict[str, Any] = {
            "schema": NOT_APPLICABLE_SCHEMA,
            "status": "WARNING",
            "warning": {
                "code": "NOT_APPLICABLE_NO_ACTIVE_HG002",
                "message": reason,
            },
            "active_analysis_units": units,
            "attempted_commands": [],
            "metrics": {},
            "roi_count": 0,
            "successful_roi_count": 0,
            "diagnostic_failed_roi_count": 0,
            "not_applicable_roi_count": len(units),
            "rows": rows,
        }
        complete = {
            "schema": NOT_APPLICABLE_SCHEMA,
            "status": "WARNING",
            "all_rois_terminal": True,
            "not_applicable": True,
            "roi_count": 0,
            "multiqc_matrix": "hiomr2_jasmine_le50_rtg_mqc.tsv",
            "warning": payload["warning"],
        }
        _json_write(staging / "terminal_receipt.json", payload)
        _json_write(staging / "not_applicable.json", payload)
        _json_write(staging / "aggregate.json", payload)
        _json_write(staging / "complete.json", complete)
        os.replace(staging, output_root)
        return payload
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    run = subparsers.add_parser("run-roi")
    run.add_argument("--assessment-json")
    for name in (
        "roi",
        "query-vcf",
        "query-tbi",
        "query-sample",
        "truth-vcf",
        "truth-tbi",
        "truth-bed",
        "truth-sample",
        "sdf",
        "output-root",
    ):
        run.add_argument(f"--{name}", required=True)
    run.add_argument("--threads", required=True, type=int)
    run.add_argument("--memory-gb", required=True, type=int)
    run.add_argument("--scratch-root", required=True)
    collect = subparsers.add_parser("aggregate")
    collect.add_argument("--receipt", action="append", default=[], required=True)
    collect.add_argument("--output-root", required=True)
    not_applicable = subparsers.add_parser("not-applicable")
    not_applicable.add_argument(
        "--analysis-unit", action="append", default=[], required=True
    )
    not_applicable.add_argument("--reason", required=True)
    not_applicable.add_argument("--output-root", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "run-roi":
            if args.threads < 1:
                raise Hiomr2JasmineRtgError("--threads must be positive")
            if args.memory_gb < 1:
                raise Hiomr2JasmineRtgError("--memory-gb must be positive")
            result = run_roi(args)
        elif args.command == "aggregate":
            result = aggregate(args)
        else:
            result = write_not_applicable(args)
    except (Hiomr2JasmineRtgError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
