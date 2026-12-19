"""Create and validate explicitly unhashed vcf-sv-stats summaries for HIOMR2."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

VCF_STATS_SCHEMA = "vcf-sv-stats.summary"
VCF_STATS_SCHEMA_VERSION = "1.1.0"
VCF_STATS_TOOL_VERSION = "1.1.2"
VCF_STATS_ROLES = (
    "tagged_cnv_vcf",
    "tagged_sv_vcf",
    "normalized_sniffles2_vcf",
    "normalized_longreadsv_vcf",
    "normalized_tiddit_vcf",
    "untagged_trussv_vcf",
    "source_reheadered_cnvscope_vcf",
)
RECEIPT_VCF_STATS_ROLES = VCF_STATS_ROLES
SUPPORTED_VCF_STATS_ROLES = VCF_STATS_ROLES

# Evidence modality is producer-owned metadata.  It must never be reconstructed
# from a containing alignment path or from a display-name suffix.
VCF_STATS_ROLE_EVIDENCE_MODALITY = {
    "tagged_cnv_vcf": "hybrid",
    "tagged_sv_vcf": "hybrid",
    "normalized_sniffles2_vcf": "lr",
    "normalized_longreadsv_vcf": "hybrid",
    "normalized_tiddit_vcf": "sr",
    "untagged_trussv_vcf": "hybrid",
    "source_reheadered_cnvscope_vcf": "sr",
}
if set(VCF_STATS_ROLE_EVIDENCE_MODALITY) != set(SUPPORTED_VCF_STATS_ROLES):
    missing = sorted(
        set(SUPPORTED_VCF_STATS_ROLES) - set(VCF_STATS_ROLE_EVIDENCE_MODALITY)
    )
    unexpected = sorted(
        set(VCF_STATS_ROLE_EVIDENCE_MODALITY) - set(SUPPORTED_VCF_STATS_ROLES)
    )
    raise RuntimeError(
        "VCF statistics evidence-modality registry is incomplete: "
        f"missing={missing!r} unexpected={unexpected!r}"
    )


def vcf_stats_evidence_modality(role: str) -> str:
    try:
        return VCF_STATS_ROLE_EVIDENCE_MODALITY[role]
    except KeyError as exc:
        raise Hiomr2VcfSvStatsError(
            f"unknown VCF statistics evidence-modality role: {role!r}"
        ) from exc


class Hiomr2VcfSvStatsError(RuntimeError):
    """Raised when a stats summary violates the HIOMR2 contract."""




def _mapping(value: object, field: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise Hiomr2VcfSvStatsError(f"{field} must be an object")
    return value


def validate_summary(
    summary_path: Path,
    *,
    input_vcf: Path | None,
    analysis_unit_uid: str,
    expected_role: str,
) -> dict[str, Any]:
    """Validate one producer summary against its exact source and identity."""

    if expected_role not in SUPPORTED_VCF_STATS_ROLES:
        raise Hiomr2VcfSvStatsError(f"unknown packaged VCF role: {expected_role!r}")
    if summary_path.is_symlink() or not summary_path.is_file():
        raise Hiomr2VcfSvStatsError(f"stats summary must be a regular file: {summary_path}")
    if not summary_path.name.endswith(".vcf-sv-stats.json"):
        raise Hiomr2VcfSvStatsError(f"invalid stats summary suffix: {summary_path}")
    if input_vcf is not None and (input_vcf.is_symlink() or not input_vcf.is_file()):
        raise Hiomr2VcfSvStatsError(f"input VCF must be a regular file: {input_vcf}")
    try:
        payload = json.loads(summary_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise Hiomr2VcfSvStatsError(f"invalid stats JSON: {summary_path}") from exc
    root = _mapping(payload, "summary")
    if (
        root.get("schema_name") != VCF_STATS_SCHEMA
        or root.get("schema_version") != VCF_STATS_SCHEMA_VERSION
        or root.get("content_signature") != "vcf-sv-stats:summary:1"
    ):
        raise Hiomr2VcfSvStatsError("vcf-sv-stats schema or content signature mismatch")
    producer = _mapping(root.get("producer"), "producer")
    if producer != {"name": "vcf-sv-stats", "version": VCF_STATS_TOOL_VERSION}:
        raise Hiomr2VcfSvStatsError(f"unexpected vcf-sv-stats producer: {producer!r}")
    source = _mapping(root.get("input"), "input")
    if source.get("complete") is not True:
        raise Hiomr2VcfSvStatsError("stats summary input is incomplete")
    if (root.get("hash_policy") != "not_performed"
            or source.get("sha256") is not None
            or root.get("payload_sha256") is not None):
        raise Hiomr2VcfSvStatsError("statistics must use explicit no-content-hash mode")
    callset = _mapping(root.get("callset"), "callset")
    if callset.get("single_sample") is not True or callset.get("vcf_sample_ids") != [
        analysis_unit_uid
    ]:
        raise Hiomr2VcfSvStatsError("stats source VCF identity mismatch")
    reports = root.get("reports")
    if not isinstance(reports, list) or len(reports) != 1:
        raise Hiomr2VcfSvStatsError("stats summary must contain exactly one report")
    report = _mapping(reports[0], "reports[0]")
    identity = _mapping(report.get("analysis_unit"), "reports[0].analysis_unit")
    if (
        identity.get("status") != "resolved"
        or identity.get("analysis_unit_id") != analysis_unit_uid
        or identity.get("display_id") != f"{analysis_unit_uid}.{expected_role}"
        or identity.get("algorithm_id") != expected_role
        or report.get("mapped_vcf_sample_ids") != [analysis_unit_uid]
    ):
        raise Hiomr2VcfSvStatsError("stats report analysis-unit mapping mismatch")
    report_id = report.get("report_id")
    if not isinstance(report_id, str) or not report_id.startswith("vss1-"):
        raise Hiomr2VcfSvStatsError("stats report identifier is invalid")
    return dict(root)


def run_stats(args: argparse.Namespace) -> dict[str, object]:
    """Run the exact released tool with an explicit one-sample identity sidecar."""

    if args.callset_role not in SUPPORTED_VCF_STATS_ROLES:
        raise Hiomr2VcfSvStatsError(
            f"callset is excluded from sv-vcf-stats: {args.callset_role!r}"
        )
    source = Path(args.input_vcf).resolve()
    output = Path(args.output).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    identity = {
        "schema_name": "vcf-sv-stats.identity",
        "schema_version": "1.0.0",
        "analysis_units": [
            {
                "analysis_unit_id": args.analysis_unit_uid,
                "display_id": f"{args.analysis_unit_uid}.{args.callset_role}",
                "algorithm_id": args.callset_role,
                "mapped_vcf_sample_ids": [args.analysis_unit_uid],
            }
        ],
    }
    with tempfile.TemporaryDirectory(prefix="hiomr2-vcf-sv-stats-", dir=output.parent) as raw:
        temporary = Path(raw)
        identity_path = temporary / "identity.json"
        summary_path = temporary / output.name
        identity_path.write_text(
            json.dumps(identity, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        command = [
            args.executable,
            "--json",
            "stats",
            "--no-content-hash",
            str(source),
            "--identity-context",
            str(identity_path),
            "--threads",
            str(args.threads),
            "--output",
            str(summary_path),
        ]
        completed = subprocess.run(command, check=False, text=True)
        if completed.returncode != 0:
            raise Hiomr2VcfSvStatsError(
                "vcf-sv-stats failed for "
                f"{args.callset_role}: exit={completed.returncode}"
            )
        payload = validate_summary(
            summary_path,
            input_vcf=source,
            analysis_unit_uid=args.analysis_unit_uid,
            expected_role=args.callset_role,
        )
        os.replace(summary_path, output)
    return {
        "status": "SUCCESS",
        "callset_role": args.callset_role,
        "analysis_unit_uid": args.analysis_unit_uid,
        "input_sha256": payload["input"]["sha256"],
        "output": str(output),
        "output_sha256": None,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-vcf", required=True)
    parser.add_argument("--analysis-unit-uid", required=True)
    parser.add_argument(
        "--callset-role", choices=SUPPORTED_VCF_STATS_ROLES, required=True
    )
    parser.add_argument("--output", required=True)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--executable", default="vcf-sv-stats")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.threads < 1:
            raise Hiomr2VcfSvStatsError("threads must be positive")
        payload = run_stats(args)
    except (Hiomr2VcfSvStatsError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(payload, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
