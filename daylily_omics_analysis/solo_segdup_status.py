"""Receipt-authorized status reporting for solo-platform SegDup callers.

Configured Illumina, Ultima, and Complete Genomics/MGI calls are represented
only by generic terminal component receipts.  Disabled genes and the
unsupported ONT solo lane are explicit ``NOT_CONFIGURED`` metadata rows and
never acquire or imply scientific artifacts.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from daylily_omics_analysis.hiomr2_component_expectations import (
    SUPPORTED_SEGDUP_GENES,
)
from daylily_omics_analysis.hiomr2_component_status import load_component_receipt


REPORT_SCHEMA = "dayoa.solo_segdup_component_status/1.0"
SCIENTIFIC_PLATFORMS = ("illumina", "ultima", "complete_genomics")
UNSUPPORTED_PLATFORMS = ("ont",)
ALL_PLATFORMS = frozenset((*SCIENTIFIC_PLATFORMS, *UNSUPPORTED_PLATFORMS))
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+-]*$")
EXPECTATION_KEYS = frozenset(
    ("analysis_unit_uid", "sample_id", "platform", "configured_genes")
)
TSV_FIELDS = (
    "Sample",
    "base_sample",
    "sample_id",
    "AnalysisUnitUID",
    "platform",
    "gene",
    "component_id",
    "status",
    "outcome",
    "reason_code",
    "reason_message",
    "execution_attempted",
    "tool_name",
    "tool_version",
    "artifact_roles",
    "authorized_artifact_paths",
    "receipt_path",
    "receipt_sha256",
)


class SoloSegdupStatusError(RuntimeError):
    """Raised when solo SegDup configuration or receipt integrity is invalid."""


def _safe_id(value: object, field: str) -> str:
    text = str(value or "").strip()
    if SAFE_ID_RE.fullmatch(text) is None:
        raise SoloSegdupStatusError(
            f"{field} must be a non-empty stable identifier: {text!r}"
        )
    return text


def parse_configured_genes(value: object, *, config_key: str) -> tuple[str, ...]:
    """Parse one exact comma-separated gene contract without aliases/defaults."""

    if not isinstance(value, str) or not value.strip():
        raise SoloSegdupStatusError(
            f"{config_key} must be a non-empty comma-separated string"
        )
    genes = tuple(token.strip() for token in value.split(","))
    if any(not token for token in genes):
        raise SoloSegdupStatusError(f"{config_key} contains a blank gene entry")
    unsupported = [gene for gene in genes if gene not in SUPPORTED_SEGDUP_GENES]
    if unsupported:
        raise SoloSegdupStatusError(
            f"{config_key} contains unsupported or aliased genes: {unsupported!r}"
        )
    duplicates = sorted(gene for gene, count in Counter(genes).items() if count > 1)
    if duplicates:
        raise SoloSegdupStatusError(
            f"{config_key} contains duplicate genes: {duplicates!r}"
        )
    return genes


def validate_expectations(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, list) or not raw:
        raise SoloSegdupStatusError("solo SegDup expectations must be a non-empty list")
    normalized: list[dict[str, object]] = []
    observed_units: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict) or set(item) != EXPECTATION_KEYS:
            raise SoloSegdupStatusError(
                f"solo SegDup expectation {index} fields differ from the schema"
            )
        unit = _safe_id(item.get("analysis_unit_uid"), "analysis_unit_uid")
        sample = _safe_id(item.get("sample_id"), "sample_id")
        platform = str(item.get("platform") or "")
        if platform not in ALL_PLATFORMS:
            raise SoloSegdupStatusError(
                f"unsupported solo SegDup platform token: {platform!r}"
            )
        if unit in observed_units:
            raise SoloSegdupStatusError(
                f"analysis unit has multiple solo SegDup platform expectations: {unit!r}"
            )
        observed_units.add(unit)
        genes_raw = item.get("configured_genes")
        if not isinstance(genes_raw, list):
            raise SoloSegdupStatusError("configured_genes must be a list")
        genes = tuple(str(gene) for gene in genes_raw)
        unsupported_genes = [
            gene for gene in genes if gene not in SUPPORTED_SEGDUP_GENES
        ]
        if unsupported_genes:
            raise SoloSegdupStatusError(
                f"configured_genes contains unsupported or aliased genes: {unsupported_genes!r}"
            )
        if len(genes) != len(set(genes)):
            raise SoloSegdupStatusError("configured_genes must be unique")
        if platform in SCIENTIFIC_PLATFORMS and not genes:
            raise SoloSegdupStatusError(
                f"configured solo SegDup platform {platform!r} requires genes"
            )
        if platform in UNSUPPORTED_PLATFORMS and genes:
            raise SoloSegdupStatusError(
                f"unsupported solo SegDup platform {platform!r} cannot configure genes"
            )
        normalized.append(
            {
                "analysis_unit_uid": unit,
                "sample_id": sample,
                "platform": platform,
                "configured_genes": list(genes),
            }
        )
    return normalized




def _configured_row(
    *,
    expectation: Mapping[str, object],
    gene: str,
    receipt_path: Path,
    receipt: Mapping[str, object],
) -> dict[str, str]:
    unit = str(expectation["analysis_unit_uid"])
    platform = str(expectation["platform"])
    artifacts = list(receipt["artifacts"])
    return {
        "Sample": f"{unit}.{platform}.solo_segdup.{gene}",
        "base_sample": unit,
        "sample_id": str(expectation["sample_id"]),
        "AnalysisUnitUID": unit,
        "platform": platform,
        "gene": gene,
        "component_id": f"segdup:{gene}",
        "status": str(receipt["status"]),
        "outcome": str(receipt["outcome"]),
        "reason_code": str(receipt["reason"]["code"]),
        "reason_message": str(receipt["reason"]["message"]),
        "execution_attempted": "yes" if receipt["execution_attempted"] else "no",
        "tool_name": str(receipt["tool"]["name"]),
        "tool_version": str(receipt["tool"]["version"]),
        "artifact_roles": ";".join(str(item["role"]) for item in artifacts),
        "authorized_artifact_paths": ";".join(
            str(item["path"]) for item in artifacts
        ),
        "receipt_path": str(receipt_path.resolve()),
        "receipt_sha256": None,
    }


def _not_configured_row(
    *,
    expectation: Mapping[str, object],
    gene: str,
    outcome: str,
    reason_code: str,
    reason_message: str,
) -> dict[str, str]:
    unit = str(expectation["analysis_unit_uid"])
    platform = str(expectation["platform"])
    return {
        "Sample": f"{unit}.{platform}.solo_segdup.{gene}",
        "base_sample": unit,
        "sample_id": str(expectation["sample_id"]),
        "AnalysisUnitUID": unit,
        "platform": platform,
        "gene": gene,
        "component_id": "segdup" if gene == "ALL" else f"segdup:{gene}",
        "status": "NOT_CONFIGURED",
        "outcome": outcome,
        "reason_code": reason_code,
        "reason_message": reason_message,
        "execution_attempted": "no",
        "tool_name": "",
        "tool_version": "",
        "artifact_roles": "",
        "authorized_artifact_paths": "",
        "receipt_path": "",
        "receipt_sha256": "",
    }


def build_report(
    *,
    expectations: object,
    receipt_paths: Iterable[Path | str],
) -> tuple[list[dict[str, str]], dict[str, object]]:
    """Validate the complete matrix and return TSV rows plus JSON metadata."""

    expected = validate_expectations(expectations)
    by_unit_platform = {
        (str(item["analysis_unit_uid"]), str(item["platform"])): item
        for item in expected
    }
    receipts: dict[tuple[str, str, str], tuple[Path, dict[str, object]]] = {}
    for value in receipt_paths:
        source = Path(value)
        receipt = load_component_receipt(source, validate_artifacts=True)
        metadata = receipt["metadata"]
        if metadata.get("analysis_mode") != "solo":
            raise SoloSegdupStatusError(
                f"solo SegDup receipt lacks metadata analysis_mode='solo': {source}"
            )
        platform = str(metadata.get("sequencing_platform") or "")
        if platform not in SCIENTIFIC_PLATFORMS:
            raise SoloSegdupStatusError(
                f"solo SegDup receipt has invalid sequencing_platform: {platform!r}"
            )
        gene = str(metadata.get("gene") or "")
        if gene not in SUPPORTED_SEGDUP_GENES:
            raise SoloSegdupStatusError(
                f"solo SegDup receipt has unsupported or aliased gene: {gene!r}"
            )
        unit = str(receipt["analysis_unit_uid"])
        sample = str(receipt["sample_id"])
        key = (unit, platform, gene)
        expectation = by_unit_platform.get((unit, platform))
        if expectation is None:
            raise SoloSegdupStatusError(
                f"unexpected solo SegDup receipt for unit/platform: {unit!r}/{platform!r}"
            )
        if sample != expectation["sample_id"]:
            raise SoloSegdupStatusError(
                "solo SegDup receipt sample identity mismatch: "
                f"expected={expectation['sample_id']!r}, observed={sample!r}"
            )
        if receipt["component_id"] != f"segdup:{gene}":
            raise SoloSegdupStatusError(
                f"solo SegDup receipt component/gene mismatch: {source}"
            )
        if gene not in expectation["configured_genes"]:
            raise SoloSegdupStatusError(
                f"receipt exists for disabled solo SegDup gene: {unit}/{platform}/{gene}"
            )
        if key in receipts:
            raise SoloSegdupStatusError(
                f"duplicate solo SegDup receipt: {unit}/{platform}/{gene}"
            )
        receipts[key] = (source, receipt)

    expected_keys = {
        (str(item["analysis_unit_uid"]), str(item["platform"]), gene)
        for item in expected
        if item["platform"] in SCIENTIFIC_PLATFORMS
        for gene in item["configured_genes"]
    }
    missing = sorted(expected_keys - set(receipts))
    unexpected = sorted(set(receipts) - expected_keys)
    if missing or unexpected:
        raise SoloSegdupStatusError(
            "solo SegDup receipt matrix is incomplete or contains undeclared entries: "
            f"missing={missing}, unexpected={unexpected}"
        )

    rows: list[dict[str, str]] = []
    for item in expected:
        platform = str(item["platform"])
        unit = str(item["analysis_unit_uid"])
        if platform in UNSUPPORTED_PLATFORMS:
            rows.append(
                _not_configured_row(
                    expectation=item,
                    gene="ALL",
                    outcome="unsupported_platform",
                    reason_code="UNSUPPORTED_PLATFORM",
                    reason_message="solo ONT SegDup calling is not configured",
                )
            )
            continue
        configured = set(item["configured_genes"])
        for gene in SUPPORTED_SEGDUP_GENES:
            if gene not in configured:
                rows.append(
                    _not_configured_row(
                        expectation=item,
                        gene=gene,
                        outcome="disabled",
                        reason_code="DISABLED_BY_PLATFORM_SEGDUP_GENES",
                        reason_message=(
                            f"gene disabled by the explicit {platform} solo SegDup gene list"
                        ),
                    )
                )
                continue
            path, receipt = receipts[(unit, platform, gene)]
            rows.append(
                _configured_row(
                    expectation=item,
                    gene=gene,
                    receipt_path=path,
                    receipt=receipt,
                )
            )

    configured_statuses = [
        row["status"] for row in rows if row["status"] != "NOT_CONFIGURED"
    ]
    if "FAIL" in configured_statuses:
        aggregate_status = "COMPLETE_WITH_FAILURES"
    elif "NO_CALL" in configured_statuses:
        aggregate_status = "COMPLETE_WITH_NO_CALLS"
    elif configured_statuses:
        aggregate_status = "PASS"
    else:
        aggregate_status = "NOT_CONFIGURED"
    report = {
        "schema": REPORT_SCHEMA,
        "aggregate_status": aggregate_status,
        "status_counts": dict(sorted(Counter(row["status"] for row in rows).items())),
        "expectations": expected,
        "rows": rows,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    return rows, report


def _atomic_write(path: Path, writer) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("w", encoding="utf-8", newline="") as handle:
            writer(handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_report(
    *,
    tsv_output: Path | str,
    json_output: Path | str,
    expectations: object,
    receipt_paths: Iterable[Path | str],
) -> None:
    rows, report = build_report(
        expectations=expectations,
        receipt_paths=receipt_paths,
    )

    def write_tsv(handle) -> None:
        writer = csv.DictWriter(handle, fieldnames=TSV_FIELDS, delimiter="\t")
        writer.writeheader()
        writer.writerows(rows)

    def write_json(handle) -> None:
        json.dump(report, handle, indent=2, sort_keys=True, allow_nan=False)
        handle.write("\n")

    _atomic_write(Path(tsv_output), write_tsv)
    _atomic_write(Path(json_output), write_json)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expectations-json", required=True)
    parser.add_argument("--receipt", action="append", default=[])
    parser.add_argument("--tsv-output", required=True)
    parser.add_argument("--json-output", required=True)
    args = parser.parse_args(argv)
    try:
        expectations = json.loads(args.expectations_json)
    except json.JSONDecodeError as exc:
        raise SoloSegdupStatusError(f"cannot parse expectations JSON: {exc}") from exc
    write_report(
        tsv_output=args.tsv_output,
        json_output=args.json_output,
        expectations=expectations,
        receipt_paths=args.receipt,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
