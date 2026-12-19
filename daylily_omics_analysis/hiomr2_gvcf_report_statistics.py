"""Build the receipt-bound HIOMR2 gVCF statistics sidecar from indexed shards."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from daylily_omics_analysis.hiomr2_component_status import load_component_receipt

SCHEMA = "dayoa.hiomr2.gvcf-report-statistics.v1"
SV_KEYS = ("DEL", "DUP", "INV", "INS", "BND", "TRA", "CNV")
ALIGN_RE = re.compile(r"/(?P<sample>[^/]+)/align/(?P<aligner>sentmm2ont)/na/snv/sentdhiomr2/")
CONTIG_RE = re.compile(r"^##contig=<ID=([^,>]+)(?:,length=(\d+))?")


def _parse_alignment(path: Path) -> tuple[str, str, str]:
    match = ALIGN_RE.search(path.as_posix())
    if not match:
        raise ValueError(
            f"HIOMR2 output path lacks an analysis-unit alignment root: {path}"
        )
    return match.group("sample"), match.group("aligner"), "na"


def _stage_sample(sample: str, aligner: str, deduper: str, caller: str) -> str:
    return ".".join((sample, aligner, deduper, caller))


def _info_value(info: str, key: str) -> str:
    prefix = key + "="
    for part in info.split(";"):
        if part.startswith(prefix):
            return part.split("=", 1)[1].strip()
    return ""


def _empty_accumulator() -> dict[str, Any]:
    return {
        "counts": Counter(),
        "total": 0,
        "no_svtype": 0,
        "other_svtype": 0,
        "min_len": None,
        "max_len": None,
        "total_abs_len": 0,
        "length_count": 0,
    }


def _accumulate_record(accumulator: dict[str, Any], line: str) -> None:
    if not line or line.startswith("#"):
        return
    accumulator["total"] += 1
    fields = line.rstrip("\n").split("\t")
    info = fields[7] if len(fields) > 7 else ""
    svtype = _info_value(info, "SVTYPE") or _info_value(info, "CNVTYPE")
    if not svtype:
        accumulator["no_svtype"] += 1
    elif svtype in SV_KEYS:
        accumulator["counts"][svtype] += 1
    else:
        accumulator["other_svtype"] += 1
    svlen = _info_value(info, "SVLEN")
    if not svlen:
        return
    try:
        value = abs(int(str(svlen).split(",", 1)[0]))
    except ValueError:
        value = 0
    if value <= 0:
        return
    accumulator["min_len"] = value if accumulator["min_len"] is None else min(accumulator["min_len"], value)
    accumulator["max_len"] = value if accumulator["max_len"] is None else max(accumulator["max_len"], value)
    accumulator["total_abs_len"] += value
    accumulator["length_count"] += 1


def _contigs(path: Path) -> list[tuple[str, int]]:
    result = subprocess.run(
        ["bcftools", "view", "--header-only", str(path)],
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        raise ValueError(f"could not read indexed gVCF header: {result.stderr.strip()}")
    contigs: list[tuple[str, int]] = []
    for line in result.stdout.splitlines():
        match = CONTIG_RE.match(line)
        if match:
            contigs.append((match.group(1), int(match.group(2) or 1)))
    if not contigs:
        raise ValueError(f"gVCF header has no declared contigs: {path}")
    return contigs


def _balanced_contig_groups(contigs: list[tuple[str, int]], workers: int) -> list[list[str]]:
    groups: list[list[str]] = [[] for _ in range(min(workers, len(contigs)))]
    weights = [0] * len(groups)
    for name, length in sorted(contigs, key=lambda item: (-item[1], item[0])):
        index = min(range(len(groups)), key=lambda candidate: (weights[candidate], candidate))
        groups[index].append(name)
        weights[index] += length
    return [group for group in groups if group]


def _scan_contigs(path: Path, contigs: list[str]) -> dict[str, Any]:
    command = ["bcftools", "view", "--no-header", "--regions", ",".join(contigs), str(path)]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert process.stdout is not None
    accumulator = _empty_accumulator()
    for line in process.stdout:
        _accumulate_record(accumulator, line)
    stderr = process.stderr.read() if process.stderr is not None else ""
    returncode = process.wait()
    if returncode:
        raise ValueError(
            f"indexed gVCF shard scan failed for {','.join(contigs)}: {stderr.strip()}"
        )
    return accumulator


def _merge_accumulators(accumulators: list[dict[str, Any]]) -> dict[str, Any]:
    merged = _empty_accumulator()
    for accumulator in accumulators:
        merged["counts"].update(accumulator["counts"])
        for key in ("total", "no_svtype", "other_svtype", "total_abs_len", "length_count"):
            merged[key] += accumulator[key]
        for key, reducer in (("min_len", min), ("max_len", max)):
            value = accumulator[key]
            if value is not None:
                merged[key] = value if merged[key] is None else reducer(merged[key], value)
    return merged


def _vcf_summary(path: Path, caller: str, *, threads: int) -> dict[str, str | int]:
    if threads < 1:
        raise ValueError(f"gVCF statistics threads must be positive, got {threads}")
    if shutil.which("bcftools") is None:
        raise ValueError("gVCF statistics requires bcftools for indexed contig scans")
    index = Path(str(path) + ".tbi")
    if not index.is_file():
        raise ValueError(f"gVCF statistics requires the declared tabix index: {index}")
    sample, aligner, deduper = _parse_alignment(path)
    groups = _balanced_contig_groups(_contigs(path), threads)
    with ThreadPoolExecutor(max_workers=len(groups)) as executor:
        accumulators = list(executor.map(lambda group: _scan_contigs(path, group), groups))
    merged = _merge_accumulators(accumulators)
    row: dict[str, str | int] = {
        "Sample": _stage_sample(sample, aligner, deduper, caller),
        "base_sample": sample,
        "aligner": aligner,
        "deduper": deduper,
        "caller": caller,
        "status": "ok" if merged["total"] else "no_records",
        "total_records": merged["total"],
        "no_svtype": merged["no_svtype"],
        "other_svtype": merged["other_svtype"],
        "min_abs_svlen": merged["min_len"] if merged["min_len"] is not None else "",
        "max_abs_svlen": merged["max_len"] if merged["max_len"] is not None else "",
        "mean_abs_svlen": round(merged["total_abs_len"] / merged["length_count"], 2) if merged["length_count"] else "",
        "source_path": str(path),
    }
    for key in SV_KEYS:
        row[key] = merged["counts"][key]
    return row


def _gvcf_artifact(receipt: dict[str, Any]) -> dict[str, Any] | None:
    matches = [item for item in receipt["artifacts"] if item["role"] == "gvcf"]
    if receipt["status"] == "PASS" and len(matches) != 1:
        raise ValueError("PASS hybrid_small_variants receipt requires exactly one gvcf artifact")
    return matches[0] if matches else None


def produce(receipt_path: Path, output: Path, *, analysis_unit: str, sample_id: str, threads: int) -> None:
    receipt = load_component_receipt(receipt_path, validate_artifacts=True, expected_analysis_unit_uid=analysis_unit, expected_sample_id=sample_id, expected_component_id="hybrid_small_variants")
    artifact = _gvcf_artifact(receipt)
    if receipt["status"] == "PASS":
        row = _vcf_summary(Path(artifact["path"]), "sentdhiomr2_gvcf", threads=threads)
        if row["base_sample"] != analysis_unit:
            raise ValueError("gVCF artifact path differs from receipt analysis unit")
        row["statistics_status"] = "computed"
    else:
        row = {"Sample": _stage_sample(analysis_unit, "sentmm2ont", "na", "sentdhiomr2_gvcf"), "base_sample": analysis_unit, "aligner": "sentmm2ont", "deduper": "na", "caller": "sentdhiomr2_gvcf", "statistics_status": "not_available", "total_records": "", **{key: "" for key in SV_KEYS}, "other_svtype": "", "no_svtype": "", "min_abs_svlen": "", "max_abs_svlen": "", "mean_abs_svlen": ""}
    row["status"] = receipt["status"]
    row["source_path"] = json.dumps([str(receipt_path), str(artifact["path"])]) if receipt["status"] == "PASS" else str(receipt_path)
    payload = {"schema": SCHEMA, "analysis_unit_uid": analysis_unit, "sample_id": sample_id, "receipt_path": str(receipt_path.resolve()), "component_status": receipt["status"], "source_artifact": artifact, "row": row}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8")


def collect(path: Path, receipt_path: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    """Read the exact declared summary; missing or mismatched summaries fail."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    expected = {"schema": SCHEMA, "analysis_unit_uid": receipt["analysis_unit_uid"], "sample_id": receipt["sample_id"], "receipt_path": str(receipt_path.resolve()), "component_status": receipt["status"], "source_artifact": _gvcf_artifact(receipt)}
    for key, value in expected.items():
        if payload.get(key) != value:
            raise ValueError(f"gVCF statistics {key} mismatch: {path}")
    row = payload["row"]
    if (row.get("base_sample") != receipt["analysis_unit_uid"] or row.get("status") != receipt["status"] or row.get("caller") != "sentdhiomr2_gvcf" or row.get("statistics_status") != ("computed" if receipt["status"] == "PASS" else "not_available")):
        raise ValueError(f"gVCF statistics row identity/status mismatch: {path}")
    return row
